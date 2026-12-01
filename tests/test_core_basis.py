"""The core trend signal reads dividend-adjusted daily bars (Alpaca
adjustment "all"), the basis its backtest uses. Every other caller keeps
the split-only bars it always had, the snapshot params and the bar fetch
carry the adjustment, and the yfinance fallback honours the basis asked for."""

import uuid
from datetime import date, timedelta

import httpx
import pandas as pd
import pytest
from sqlalchemy import select

from midas.config import settings
from midas.models import AuditEvent, DataSnapshot, ResearchArtifact
from midas.strategy import core
from midas.tools import market_data
from midas.tools.base import ToolContext, ToolError, ToolResult
from midas.tools.registry import TOOLS


@pytest.fixture(autouse=True)
def core_settings(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "autonomy_level", 1)
    monkeypatch.setattr(settings, "core_enabled", True)
    monkeypatch.setattr(settings, "core_universe", "ACME,BOLT")
    monkeypatch.setattr(settings, "core_allocation_pct", 60.0)
    monkeypatch.setattr(settings, "core_trend_window", 20)
    monkeypatch.setattr(settings, "fractional_shares", True)


def _bar(day: str, close: float) -> dict:
    return {"t": f"{day}T05:00:00Z", "o": close, "h": close, "l": close, "c": close, "v": 1000}


def _alpaca_by_adjustment(monkeypatch):
    """A fake Alpaca that serves a different close per adjustment, so a
    mix-up shows in the data. Returns the list of params received."""
    calls: list[dict] = []
    close = {"split": 733.60, "all": 731.27}

    def fake_get(url, *, params=None, headers=None, timeout=None):
        calls.append(dict(params))
        body = {"bars": [_bar("2026-11-30", close[params["adjustment"]])], "next_page_token": None}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "openai_api_key", "x")  # else effective_demo_mode stays on
    monkeypatch.setattr(settings, "alpaca_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_api_secret", "s")
    monkeypatch.setattr(market_data.httpx, "get", fake_get)
    return calls


def test_alpaca_bars_default_to_split_only_and_pass_all_when_asked(monkeypatch):
    calls = _alpaca_by_adjustment(monkeypatch)
    assert market_data._alpaca_bars("SPY", 1)[-1]["close"] == 733.60
    assert market_data._alpaca_bars("SPY", 1, adjustment="all")[-1]["close"] == 731.27
    assert [c["adjustment"] for c in calls] == ["split", "all"]


def test_get_daily_bars_default_is_split_only_and_other_callers_are_unchanged(monkeypatch):
    calls = _alpaca_by_adjustment(monkeypatch)
    assert market_data.get_daily_bars("SPY", 5).data[-1]["close"] == 733.60
    assert market_data.get_daily_bars("SPY", days=5).source == "alpaca"
    assert {c["adjustment"] for c in calls} == {"split"}
    # the tool schema the committee agents see does not offer the parameter
    assert "adjustment" not in TOOLS["get_daily_bars"].parameters["properties"]


def test_alternating_bases_never_serve_each_other(monkeypatch, db):
    _alpaca_by_adjustment(monkeypatch)
    execute = ToolContext(db).executor(TOOLS)
    seen = []
    for adj in ("all", "split", "all", "split"):
        args = {"ticker": "SPY", "days": 5}
        if adj == "all":
            args["adjustment"] = "all"
        seen.append(execute("get_daily_bars", args)["data"][-1]["close"])
    assert seen == [731.27, 733.60, 731.27, 733.60]
    params = [s.params for s in db.scalars(select(DataSnapshot).order_by(DataSnapshot.created_at))]
    assert [p.get("adjustment", "split") for p in params] == ["all", "split", "all", "split"]


def test_an_unknown_adjustment_is_refused(monkeypatch):
    _alpaca_by_adjustment(monkeypatch)
    with pytest.raises(ToolError):
        market_data.get_daily_bars("SPY", 5, adjustment="dividends")


class _FakeYF:
    def __init__(self):
        self.asked: list[bool] = []

    def Ticker(self, ticker):  # noqa: N802 - mirrors yfinance
        outer = self

        class _T:
            def history(self, period=None, auto_adjust=True, **kw):
                outer.asked.append(auto_adjust)
                idx = pd.DatetimeIndex([pd.Timestamp("2026-11-30")])
                close = 731.27 if auto_adjust else 733.60
                return pd.DataFrame(
                    {
                        "Open": [close],
                        "High": [close],
                        "Low": [close],
                        "Close": [close],
                        "Volume": [1000],
                    },
                    index=idx,
                )

        return _T()


def test_the_yfinance_fallback_returns_the_basis_asked_for(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "openai_api_key", "x")
    monkeypatch.setattr(settings, "alpaca_api_key", "")
    monkeypatch.setattr(settings, "alpaca_api_secret", "")
    yf = _FakeYF()
    monkeypatch.setattr(market_data, "_yf", lambda: yf)
    adj = market_data.get_daily_bars("SPY", 5, adjustment="all")
    split = market_data.get_daily_bars("SPY", 5)
    assert adj.source == split.source == "yfinance"
    assert adj.data[-1]["close"] == 731.27 and split.data[-1]["close"] == 733.60
    assert yf.asked == [True, False]  # dividend-adjusted for "all", split-only for "split"


def test_an_alpaca_outage_falls_back_on_the_same_basis(monkeypatch):
    _alpaca_by_adjustment(monkeypatch)

    def down(url, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(market_data.httpx, "get", down)
    yf = _FakeYF()
    monkeypatch.setattr(market_data, "_yf", lambda: yf)
    assert market_data.get_daily_bars("SPY", 5, adjustment="all").data[-1]["close"] == 731.27
    assert market_data.get_daily_bars("SPY", 5).data[-1]["close"] == 733.60


def _recording_bars(calls):
    today = date.fromisoformat(core.today_et())
    last = today - timedelta(days=1)

    def bars(ticker: str, days: int = 60, adjustment: str = "split") -> ToolResult:
        calls.append((ticker, days, adjustment))
        data = [
            {
                "date": (last - timedelta(days=24 - i)).isoformat(),
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 1,
            }
            for i, c in enumerate(100.0 + i for i in range(25))
        ]
        return ToolResult(data=data, source="test")

    return bars


def test_the_core_requests_adjusted_bars_for_its_signal(db, monkeypatch):
    calls: list = []
    monkeypatch.setattr(TOOLS["get_daily_bars"], "fn", _recording_bars(calls))
    core.build_plan(db)
    signal = [c for c in calls if c[1] == settings.core_trend_window + 10]
    assert {c[0] for c in signal} == {"ACME", "BOLT"}
    assert all(c[2] == "all" for c in signal)


def test_the_plan_and_the_audit_event_record_source_and_adjustment(db, monkeypatch):
    monkeypatch.setattr(TOOLS["get_daily_bars"], "fn", _recording_bars([]))
    result = core.run_rebalance(db, force=True)
    db.commit()
    artifact = db.get(ResearchArtifact, uuid.UUID(result["artifact_id"]))
    assert artifact.content["bars_adjustment"] == "all"
    assert artifact.content["bars_source"] == "test"
    assert artifact.content["trend"]["ACME"]["adjustment"] == "all"
    assert artifact.content["trend"]["ACME"]["source"] == "test"
    planned = db.scalar(select(AuditEvent).where(AuditEvent.event_type == "core.planned"))
    assert planned.payload["bars_adjustment"] == "all"
    assert planned.payload["bars_source"] == "test"
    snap = db.scalars(
        select(DataSnapshot).where(DataSnapshot.tool_name == "get_daily_bars")
    ).first()
    assert snap.params["adjustment"] == "all"
    # plans stored before the fields existed still load
    legacy = {k: v for k, v in artifact.content.items() if not k.startswith("bars_")}
    assert core.CorePlan.from_content(legacy).bars_adjustment == ""
    assert core.CorePlan.from_content(artifact.content).bars_adjustment == "all"


def test_the_core_docstring_names_the_basis():
    assert "dividend-adjusted" in (core.__doc__ or "")
