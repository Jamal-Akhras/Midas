"""The core trend rule has a hysteresis band: a slice that is not held is
entered only above average x (1 + b); a held slice is left only below
average x (1 - b); in between it keeps its state. Band 0 is the bare
`close > average` rule. Live (`trend_targets`) and the backtest
(`strategies.tactical_sma`) share one function, `trend_state`."""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from midas.config import DEFAULT_CORE_TREND_BAND_PCT, Settings, settings
from midas.research import strategies
from midas.research.data import PriceData
from midas.strategy import core
from midas.strategy.core import trend_targets
from midas.strategy.trend import trend_state

W = 20


def _series(last: float, sma_target: float = 100.0) -> list[float]:
    """W closes whose last value is `last` and whose W-day average is
    exactly `sma_target`."""
    rest = (sma_target * W - last) / (W - 1)
    return [rest] * (W - 1) + [last]


def test_the_band_setting_defaults_to_one_percent():
    assert DEFAULT_CORE_TREND_BAND_PCT == 1.0
    assert Settings.model_fields["core_trend_band_pct"].default == 1.0
    assert settings.core_trend_band_pct == 1.0


@pytest.mark.parametrize("last", [99.0, 99.99, 100.0, 100.01, 101.0, 130.0, 60.0])
@pytest.mark.parametrize("held", [True, False])
def test_band_zero_is_the_old_rule_whether_or_not_held(last, held):
    series = _series(last)
    sma = sum(series) / W
    assert trend_state(last, sma, held, 0.0) == (last > sma)
    targets, detail = trend_targets({"A": series}, W, band_pct=0.0, held={"A"} if held else set())
    assert (targets["A"] > 0) == (series[-1] > sum(series) / W)
    assert detail["A"]["above"] == (series[-1] > sum(series) / W)


def test_a_slice_not_held_needs_more_than_the_band_to_enter():
    sma = 100.0
    assert trend_state(100.9, sma, False, 1.0) is False  # above, inside the band
    assert trend_state(101.0, sma, False, 1.0) is False  # exactly on the edge
    assert trend_state(101.1, sma, False, 1.0) is True


def test_a_held_slice_survives_a_dip_smaller_than_the_band_and_leaves_beyond_it():
    sma = 100.0
    assert trend_state(99.5, sma, True, 1.0) is True  # below the average, inside the band
    assert trend_state(99.0, sma, True, 1.0) is True  # exactly on the edge
    assert trend_state(98.9, sma, True, 1.0) is False


def test_between_the_edges_the_slice_keeps_its_state():
    for last in (99.2, 100.0, 100.8):
        assert trend_state(last, 100.0, True, 1.0) is True
        assert trend_state(last, 100.0, False, 1.0) is False


def test_the_spy_case_of_2026_11_30_not_held_is_out_and_held_is_kept():
    """732.92 against 733.60 on the raw basis: 0.09% under the average."""
    series = _series(732.92, sma_target=733.60)
    out, _ = trend_targets({"SPY": series}, W, band_pct=1.0, held=set())
    kept, detail = trend_targets({"SPY": series}, W, band_pct=1.0, held={"SPY"})
    assert out["SPY"] == 0.0
    assert kept["SPY"] == 1.0
    assert detail["SPY"]["held"] is True and detail["SPY"]["band_pct"] == 1.0


def test_trend_targets_defaults_to_the_setting_and_an_empty_book():
    series = _series(100.5)  # +0.5% over the average
    flat, _ = trend_targets({"A": series}, W)  # default band 1.0, nothing held
    assert flat["A"] == 0.0
    targets, _ = trend_targets({"A": series}, W, held={"A"})
    assert targets["A"] == 1.0


def test_negative_band_is_refused():
    with pytest.raises(ValueError):
        trend_state(100.0, 100.0, False, -1.0)


# ---------- live: "held" is an open core position ----------


def test_build_plan_reads_held_from_the_open_core_positions(db, monkeypatch):
    from midas.tools.base import ToolResult
    from midas.tools.registry import TOOLS

    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "autonomy_level", 1)
    monkeypatch.setattr(settings, "core_universe", "ACME,BOLT")
    monkeypatch.setattr(settings, "core_trend_window", W)
    monkeypatch.setattr(settings, "fractional_shares", True)
    last = date.fromisoformat(core.today_et()) - timedelta(days=1)

    def serve(series):
        def bars(ticker: str, days: int = 60, adjustment: str = "split") -> ToolResult:
            n = len(series)
            data = [
                {
                    "date": (last - timedelta(days=n - 1 - i)).isoformat(),
                    "open": c,
                    "high": c,
                    "low": c,
                    "close": c,
                    "volume": 1,
                }
                for i, c in enumerate(series)
            ]
            return ToolResult(data=data, source="test")

        monkeypatch.setattr(TOOLS["get_daily_bars"], "fn", bars)

    serve(_series(99.5))  # 0.5% under the average, inside the band
    empty = core.build_plan(db)
    assert empty.targets["ACME"] == 0.0 and empty.trend["ACME"]["held"] is False

    serve(_series(110.0))  # clearly above: both slices are bought
    assert core.run_rebalance(db, force=True)["status"] == "executed"
    db.commit()
    assert {p.ticker for p in core.core_positions(db)} >= {"ACME", "BOLT"}

    serve(_series(99.5))  # the same dip, now with the slices held: kept
    plan = core.build_plan(db)
    assert plan.targets["ACME"] > 0 and plan.trend["ACME"]["held"] is True
    assert plan.targets["BOLT"] > 0
    serve(_series(98.0))  # beyond the band: left
    plan = core.build_plan(db)
    assert plan.targets["ACME"] == 0.0 and plan.trend["ACME"]["held"] is True


# ---------- the backtest runs the same rule ----------


def _prices(paths: dict[str, list[float]]) -> PriceData:
    idx = pd.bdate_range("2020-01-01", periods=len(next(iter(paths.values()))))
    close = pd.DataFrame(paths, index=idx)
    return PriceData(
        open=close,
        high=close,
        low=close,
        close=close,
        volume=pd.DataFrame(1e8, index=idx, columns=close.columns),
        cash_daily=pd.Series(0.0, index=idx),
        universes={},
    )


def _wobble(seed: int) -> list[float]:
    """A path that hovers around its own average, so a band matters."""
    rng = np.random.default_rng(seed)
    return list(100 * np.exp(np.cumsum(rng.normal(0.0, 0.012, 420))))


@pytest.mark.parametrize("band", [0.0, 1.0, 2.5])
def test_the_backtest_and_the_live_rule_agree_month_by_month(band):
    from midas.research.portfolio import monthly_calendar

    paths = {"A": _wobble(1), "B": _wobble(2), "C": _wobble(3)}
    data = _prices(paths)
    win = 50
    back = strategies.tactical_sma(data, list(paths), window=win, band_pct=band)
    assert len(back) > 5

    sig, reb = monthly_calendar(data.index)
    held: set[str] = set()
    checked = 0
    for sd, rd in zip(sig, reb, strict=True):
        pos = data.index.get_loc(sd)
        if pos + 1 < win:
            continue
        closes = {a: list(data.close[a].iloc[: pos + 1]) for a in paths}
        live, _ = trend_targets(closes, win, band_pct=band, held=held)
        assert live == pytest.approx(back.loc[rd].to_dict()), (sd, band)
        held = {a for a, w in live.items() if w > 0}
        checked += 1
    assert checked == len(back)


def test_the_band_cuts_switches_in_the_backtest():
    paths = {"A": _wobble(5), "B": _wobble(6)}
    data = _prices(paths)

    def switches(band: float) -> int:
        weights = strategies.tactical_sma(data, list(paths), window=30, band_pct=band)
        return int((weights.diff().abs() > 0).sum().sum())

    assert switches(3.0) < switches(0.0)


def test_the_backtest_default_band_is_the_setting_default():
    import inspect

    sig = inspect.signature(strategies.tactical_sma)
    assert sig.parameters["band_pct"].default == DEFAULT_CORE_TREND_BAND_PCT


def test_the_band_is_part_of_the_strategy_fingerprint(monkeypatch):
    from midas.scheduler import monitor

    before = monitor._strategy_fingerprint()
    monkeypatch.setattr(settings, "core_trend_band_pct", 2.0)
    assert monitor._strategy_fingerprint() != before
