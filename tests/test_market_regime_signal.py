"""The market regime flag is the core book's trend fact for SPY: the last
COMPLETED daily close against the 200-day average of completed closes, on
the core's price basis, strict `>` and no hysteresis band. Computed at
00:05 UTC or mid-session, it reads the same bar."""

from datetime import date, timedelta

import pytest

from midas.config import settings
from midas.models import SystemState
from midas.scheduler import monitor
from midas.scheduler.monitor import (
    market_regime as real_market_regime,
)  # conftest stubs the attribute
from midas.strategy import core
from midas.tools import market_data
from midas.tools.base import ToolResult

TODAY = "2026-12-01"


def _bars(closes: list[float], last_date: date) -> list[dict]:
    n = len(closes)
    return [
        {"date": (last_date - timedelta(days=n - 1 - i)).isoformat(), "close": c}
        for i, c in enumerate(closes)
    ]


@pytest.fixture
def feed(monkeypatch):
    """Fake the bar fetch; records the keyword arguments of each request."""
    calls: list[dict] = []
    state = {"bars": []}

    def fake(ticker, days=60, adjustment="split"):
        calls.append({"ticker": ticker, "days": days, "adjustment": adjustment})
        return ToolResult(data=state["bars"], source="test")

    monkeypatch.setattr(market_data, "get_daily_bars", fake)
    monkeypatch.setattr(core, "today_et", lambda: TODAY)
    monkeypatch.setattr(settings, "regime_filter_enabled", True)
    monkeypatch.setitem(monitor._regime_cache, "date", "")
    return type("Feed", (), {"calls": calls, "state": state})


def _completed(feed, closes, partial=None):
    last = date(2026, 11, 30)
    bars = _bars(closes, last)
    if partial is not None:
        bars.append({"date": TODAY, "close": partial})
    feed.state["bars"] = bars


def test_partial_last_bar_is_ignored(db, feed):
    # 199 closes at 100 and a completed close of 90: average ~99.95, close 90
    _completed(feed, [100.0] * 199 + [90.0], partial=500.0)
    out = real_market_regime(db)
    assert out["risk_on"] is False  # the partial 500 would have said risk-on
    assert out["signal_date"] == "2026-11-30"


def test_same_answer_whether_or_not_the_partial_bar_exists(db, feed):
    _completed(feed, [100.0] * 199 + [110.0])
    before = real_market_regime(db)
    monitor._regime_cache["date"] = ""
    _completed(feed, [100.0] * 199 + [110.0], partial=1.0)
    after = real_market_regime(db)
    assert (before["risk_on"], before["signal_date"]) == (after["risk_on"], after["signal_date"])
    assert before["risk_on"] is True


def test_equality_is_risk_off(db, feed):
    _completed(feed, [100.0] * 200)  # close == average
    assert real_market_regime(db)["risk_on"] is False


def test_fetch_asks_for_the_cores_adjustment(db, feed):
    _completed(feed, [100.0] * 200)
    real_market_regime(db)
    assert feed.calls[0]["ticker"] == "SPY"
    assert feed.calls[0]["adjustment"] == core.SIGNAL_ADJUSTMENT == "all"


def test_stored_detail_carries_the_signal_date_and_adjustment(db, feed):
    _completed(feed, [100.0] * 199 + [110.0], partial=50.0)
    real_market_regime(db)
    value = db.get(SystemState, "market_regime").value
    assert value["signal_date"] == "2026-11-30"
    assert value["adjustment"] == "all"
    assert "2026-11-30" in value["detail"]
    assert set(value) >= {"date", "risk_on", "detail"}


def test_existing_consumer_still_reads_the_stored_value(db, feed):
    _completed(feed, [100.0] * 199 + [90.0])
    real_market_regime(db)
    from midas.risk import engine

    assert engine.regime_throttle(db) == min(float(settings.regime_throttle), 1.0)


def test_band_setting_does_not_touch_the_regime(db, feed, monkeypatch):
    monkeypatch.setattr(settings, "core_trend_band_pct", 5.0)
    _completed(feed, [100.0] * 199 + [101.0])  # above average, inside a 5% band
    assert real_market_regime(db)["risk_on"] is True
