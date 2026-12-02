"""The market regime flag is the core book's trend fact for SPY: the last
COMPLETED daily close against the 200-day average of completed closes, on
the core's price basis, strict `>` and no hysteresis band. Computed at
00:05 UTC or mid-session, it reads the same bar."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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
    monkeypatch.setitem(monitor._regime_cache, "session", "")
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
    monitor._regime_cache.update(date="", session="")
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


# --- the clock: one answer per New York day, whatever the uptime -----------


@pytest.fixture
def clock(monkeypatch):
    """A movable clock for monitor and core, and a feed that, like Alpaca,
    serves today's (partial or complete) bar once 09:30 New York has passed."""
    now = {"t": None}
    monkeypatch.setattr(monitor, "utcnow", lambda: now["t"])
    monkeypatch.setattr(core, "utcnow", lambda: now["t"])
    monkeypatch.setattr(settings, "regime_filter_enabled", True)
    monitor._regime_cache.update(date="", session="")
    closes = {date(2026, 11, 30): 101.0, date(2026, 12, 1): 90.0}

    def fake(ticker, days=60, adjustment="split"):
        et = now["t"].astimezone(ZoneInfo("America/New_York"))
        last = et.date()
        if (et.hour, et.minute) < (9, 30):
            last -= timedelta(days=1)
        out, d = [], last
        while len(out) < days:
            if d.weekday() < 5:
                out.append({"date": d.isoformat(), "close": closes.get(d, 100.0)})
            d -= timedelta(days=1)
        return ToolResult(data=out[::-1], source="test")

    monkeypatch.setattr(market_data, "get_daily_bars", fake)
    return now


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_overnight_loop_and_fresh_start_read_the_same_bar(db, clock):
    # the loop's first pass after 00:00 UTC is Tue 19:05 New York: Tuesday's
    # close is final but today_et() is still Tuesday, so the cache from this
    # pass may only live until New York midnight
    clock["t"] = _utc(2026, 12, 2, 0, 5)
    first = real_market_regime(db)
    clock["t"] = _utc(2026, 12, 2, 15, 30)  # Wed 10:30 ET, same process
    through_the_night = real_market_regime(db)
    monitor._regime_cache.update(date="", session="")  # a restart at 10:30 ET
    fresh = real_market_regime(db)
    assert through_the_night["signal_date"] == fresh["signal_date"] == "2026-12-01"
    assert through_the_night["risk_on"] == fresh["risk_on"] is False
    assert first["signal_date"] == "2026-11-30"  # the pre-midnight read stays stale


def test_stored_utc_date_follows_the_clock_between_midnights(db, clock):
    # 00:05 UTC is still Tuesday in New York: the decision stands, but the
    # stored `date` (which the UI compares with the UTC date) must be today's
    clock["t"] = _utc(2026, 12, 1, 23, 0)
    real_market_regime(db)
    clock["t"] = _utc(2026, 12, 2, 0, 5)
    real_market_regime(db)
    assert db.get(SystemState, "market_regime").value["date"] == "2026-12-02"


# --- the window is the regime's own --------------------------------------


def test_window_is_independent_of_the_core_setting(db, feed, monkeypatch):
    monkeypatch.setattr(settings, "core_trend_window", 20)
    _completed(feed, [100.0] * 150 + [200.0] * 49 + [90.0])
    # a 20-day window would read this as below nothing: the 200d average is ~126
    out = real_market_regime(db)
    assert out["risk_on"] is False
    assert feed.calls[0]["days"] == 210 <= 250


# --- a failed fetch is not a fact ------------------------------------------


def test_failed_fetch_keeps_the_stored_regime_and_is_not_cached(db, feed, monkeypatch):
    _completed(feed, [100.0] * 199 + [90.0])
    assert real_market_regime(db)["risk_on"] is False
    monitor._regime_cache.update(date="", session="")

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(market_data, "get_daily_bars", boom)
    out = real_market_regime(db)
    assert out["risk_on"] is False
    assert "last stored" in out["detail"]
    assert db.get(SystemState, "market_regime").value["risk_on"] is False
    assert monitor._regime_cache["session"] == ""  # not cached: the next pass retries


def test_failed_fetch_with_nothing_stored_defaults_risk_on_uncached(db, feed, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(market_data, "get_daily_bars", boom)
    out = real_market_regime(db)
    assert out["risk_on"] is True
    assert "defaulting risk-on" in out["detail"]
    assert monitor._regime_cache["session"] == ""
    assert db.get(SystemState, "market_regime") is None


def test_too_few_bars_is_named_and_not_cached(db, feed):
    _completed(feed, [100.0] * 199 + [90.0])
    real_market_regime(db)
    monitor._regime_cache.update(date="", session="")
    _completed(feed, [100.0] * 50)
    out = real_market_regime(db)
    assert "too few bars" in out["detail"]
    assert out["risk_on"] is False  # the stored risk-off stands
    assert monitor._regime_cache["session"] == ""


# --- durability and silence ------------------------------------------------


def test_stored_row_survives_a_later_rollback(db, factory, feed):
    _completed(feed, [100.0] * 199 + [90.0])
    real_market_regime(db)
    db.rollback()  # a later failure in the same pass
    with factory() as fresh:
        row = fresh.get(SystemState, "market_regime")
        assert row is not None and row.value["risk_on"] is False


def _boom(*a, **k):
    raise RuntimeError("down")


def _alerts(db):
    from sqlalchemy import select

    from midas.models import AuditEvent

    return list(db.scalars(select(AuditEvent).where(AuditEvent.event_type == "ops.alert")))


def test_outage_alerts_once_per_new_york_day(db, feed, monkeypatch):
    _completed(feed, [100.0] * 199 + [90.0])
    real_market_regime(db)  # a stored risk-off, signal 2026-11-30
    monitor._regime_cache.update(date="", session="")
    monkeypatch.setattr(market_data, "get_daily_bars", _boom)
    for _ in range(3):
        real_market_regime(db)
    alerts = _alerts(db)
    assert len(alerts) == 1
    assert "risk-off" in alerts[0].summary and "2026-11-30" in alerts[0].summary
    monkeypatch.setattr(core, "today_et", lambda: "2026-12-02")  # a new day
    real_market_regime(db)
    real_market_regime(db)
    assert len(_alerts(db)) == 2


def test_no_alert_when_the_fetch_works(db, feed):
    _completed(feed, [100.0] * 199 + [90.0])
    real_market_regime(db)
    assert _alerts(db) == []
