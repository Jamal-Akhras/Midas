"""The swing book never sizes past the cash that exists.

2026-12-02: equity $973.85, cash $146.07, a 15% swing budget = $146.08. A
full-size entry was sized one cent over the cash and the paper broker refused
it after the committee had spent its model budget. The size is now capped by
spendable cash, and the committee is quoted the room the cycle gate uses."""

import pytest

from midas.config import settings
from midas.execution import executor, paper_broker
from midas.models import Order, OrderStatus
from midas.pipeline import committee
from midas.risk import engine
from tests.test_execution_entry_gate import _open_position, _quote, _thesis


@pytest.fixture(autouse=True)
def _live_shape(monkeypatch):
    monkeypatch.setattr(settings, "autonomy_level", 2)
    monkeypatch.setattr(settings, "fractional_shares", True)
    monkeypatch.setattr(settings, "regime_filter_enabled", False)
    monkeypatch.setattr(settings, "core_enabled", True)
    monkeypatch.setattr(settings, "core_allocation_pct", 85.0)  # the swing budget is 15%
    monkeypatch.setattr(settings, "max_notional_pct_per_trade", 15.0)
    monkeypatch.setattr(settings, "per_trade_risk_pct", 5.0)  # the notional cap binds, not risk
    monkeypatch.setattr(settings, "min_swing_notional_usd", 25.0)
    monkeypatch.setattr(settings, "min_reward_to_risk", 0.0)


def _core_account(db, monkeypatch, *, cash, equity, price=100.0):
    """The live shape: cash plus a core position that makes up the rest."""
    paper_broker.set_account(db, cash=cash, equity=equity)
    core = _open_position(db, "SGOV", qty=round((equity - cash) / 100.0, 6), avg_price=100.0)
    core.book = "core"
    db.flush()
    _quote(monkeypatch, price)
    marks = {"SGOV": 100.0}
    monkeypatch.setattr(paper_broker, "mark_price", lambda db, o: marks.get(o.symbol, price))


def test_room_never_exceeds_cash(db, monkeypatch):
    _core_account(db, monkeypatch, cash=146.07, equity=973.85)
    room = engine.swing_room_usd(db, 973.85)  # the budget alone would say $146.08
    assert room == pytest.approx(146.07 * (1 - engine.CASH_FILL_ALLOWANCE))
    assert room < 146.07


def test_room_with_ample_cash_is_the_budget(db, monkeypatch):
    paper_broker.set_account(db, cash=1_000.0, equity=1_000.0)
    assert engine.swing_room_usd(db, 1_000.0) == pytest.approx(150.0)


def test_the_cent_short_entry_is_sized_to_the_cash_and_the_broker_accepts_it(db, monkeypatch):
    _core_account(db, monkeypatch, cash=146.07, equity=973.85)
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    order = executor.execute_thesis(db, th, approved_by="test")
    assert order.status == OrderStatus.filled, order.error
    assert order.qty * 100.0 <= 146.07
    assert order.qty * 100.0 >= 140.0  # still a near-full position, not a token one


def test_a_fill_at_the_limit_cannot_exceed_cash(db, monkeypatch):
    cash = 146.07
    _core_account(db, monkeypatch, cash=cash, equity=973.85, price=100.0)
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    order = executor.execute_thesis(db, th, approved_by="test")
    assert order.limit_price == 100.0
    # worst case the broker allows: filled at the limit, rounded up to 3 decimals
    assert (order.qty + 0.0005) * order.limit_price <= cash
    assert paper_broker.get_account(db)["cash"] >= 0.0


def test_a_cash_limited_size_under_the_minimum_is_skipped_with_a_reason(db, monkeypatch):
    _core_account(db, monkeypatch, cash=20.0, equity=847.78)
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    with pytest.raises(
        executor.ExecutionRefused, match="cash-limited size .* below the .* minimum"
    ):
        executor.execute_thesis(db, th, approved_by="test")
    assert db.query(Order).count() == 0


def test_ample_cash_sizes_exactly_as_before(db, monkeypatch):
    paper_broker.set_account(db, cash=1_000.0, equity=1_000.0)
    _quote(monkeypatch, 100.0)
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    order = executor.execute_thesis(db, th, approved_by="test")
    assert order.status == OrderStatus.filled
    assert order.qty == pytest.approx(1.5)  # 15% of $1,000 at $100: the notional cap
    assert "cash_cap" not in order.risk_check["checks"]


def test_the_committee_is_quoted_the_gates_room_not_sixty_percent(db, monkeypatch):
    monkeypatch.setattr(settings, "max_total_notional_pct", 60.0)
    _core_account(db, monkeypatch, cash=146.07, equity=973.85)
    text = committee.swing_budget_text(db)
    room = engine.swing_room_usd(db, 973.85)
    assert f"${room:,.2f}" in text
    assert "584" not in text  # 60% of equity


def test_the_notional_cap_rounds_down_so_it_cannot_pass_the_budget(db, monkeypatch):
    # core drifted: cash $155.82 is above the 15% budget of $146.0775, so the
    # budget (not cash) binds; 1.461 shares at $100 would be $146.10
    _core_account(db, monkeypatch, cash=155.82, equity=973.85)
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    order = executor.execute_thesis(db, th, approved_by="test")
    assert order.status == OrderStatus.filled, order.error
    assert order.qty * 100.0 <= 973.85 * 0.15


def test_the_committee_sizes_with_the_cash_cap_the_executor_will_use(db, monkeypatch):
    _core_account(db, monkeypatch, cash=146.07, equity=973.85)
    seen = {}
    real = engine.check_shares_trade

    def spy(db, **kw):
        seen.update(kw)
        return real(db, **kw)

    monkeypatch.setattr(engine, "check_shares_trade", spy)
    committee._provisional_shares_check(db, equity=973.85, spot=100.0, stop=98.0, sector="Tech")
    assert seen["spendable_cash"] == pytest.approx(engine.spendable_cash_usd(db))


def test_a_cash_skipped_thesis_is_noted_once_not_every_pass(db, monkeypatch):
    from midas.models import AuditEvent
    from midas.scheduler import monitor

    _core_account(db, monkeypatch, cash=20.0, equity=847.78)
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    for _ in range(4):
        monitor.execute_approved_theses(db)
        db.commit()
    events = db.query(AuditEvent).all()
    assert [e for e in events if e.event_type == "order.refused"] == []
    noted = [e for e in events if e.event_type == "thesis.cash_limited"]
    assert len(noted) == 1
    assert noted[0].subject_id == th.id
    assert "is below the $25 minimum" in noted[0].summary
    assert len(noted[0].summary) < 160


def test_the_cycle_stops_running_committees_once_the_room_is_gone(factory, monkeypatch):
    from midas.pipeline import committee as committee_mod
    from midas.pipeline import screen
    from midas.scheduler import monitor

    monkeypatch.setattr(settings, "auto_cycle_weekdays", "mon,tue,wed,thu,fri,sat,sun")
    monkeypatch.setattr(settings, "auto_cycle_max_committees", 5)
    monkeypatch.setattr(monitor, "_minutes_since_open", lambda: 75.0)
    cands = [{"ticker": t, "score": s} for t, s in (("AAA", 3), ("BBB", 2), ("CCC", 1))]
    monkeypatch.setattr(screen, "run_screen", lambda f, r: {"candidates": cands})
    ran = []

    class _Status:
        value = "done"

    def fake_committee(session_factory, router, ticker):
        ran.append(ticker)
        with session_factory() as db:  # the first one is approved: it holds the slot
            _thesis(db, ticker, lo=99.0, hi=100.0, stop=95.0)
            db.commit()
        return type("R", (), {"status": _Status})()

    monkeypatch.setattr(committee_mod, "run_committee", fake_committee)
    with factory() as db:
        paper_broker.set_account(db, cash=1_000.0, equity=1_000.0)
        db.commit()
    out = monitor.maybe_auto_cycle(factory, None)
    assert ran == ["AAA"]
    assert out["committees"]["BBB"].startswith("skipped (no room")
    assert out["committees"]["CCC"].startswith("skipped (no room")


def test_a_cap_landing_exactly_on_a_step_is_not_refused_for_float_dust(db):
    # 15% of 973.85 / 194.77 = 0.75 shares exactly on a 0.001 step; the
    # product 0.75 x 194.77 overshoots the budget by ~3e-14 in floating point
    assert 0.75 * 194.77 > 973.85 * 15.0 / 100  # the dust this test is built on
    paper_broker.set_account(db, cash=973.85, equity=973.85)
    rc = engine.check_shares_trade(
        db, account_equity=973.85, entry_price=194.77, stop_price=190.0, spendable_cash=973.85
    )
    assert rc.max_qty == 0.75
    assert rc.checks["total_exposure"]["ok"] is True, rc.checks


def test_cash_limited_with_the_book_full_reports_every_refusal(db, monkeypatch):
    monkeypatch.setattr(settings, "max_open_positions", 1)
    _core_account(db, monkeypatch, cash=20.0, equity=847.78)
    _open_position(db, "HELD", qty=1.0, avg_price=50.0)  # a swing position: the book is full
    th = _thesis(db, "AAA", lo=99.0, hi=100.0, stop=95.0)
    with pytest.raises(executor.ExecutionRefused, match="max_open_positions") as exc:
        executor.execute_thesis(db, th, approved_by="test")
    assert not isinstance(exc.value, executor.CashLimited)


def test_skipped_candidates_are_saved_for_the_ui(factory, monkeypatch):
    from midas.models import SystemState
    from midas.pipeline import committee as committee_mod
    from midas.pipeline import screen
    from midas.scheduler import monitor

    monkeypatch.setattr(settings, "auto_cycle_weekdays", "mon,tue,wed,thu,fri,sat,sun")
    monkeypatch.setattr(settings, "auto_cycle_max_committees", 5)
    monkeypatch.setattr(monitor, "_minutes_since_open", lambda: 75.0)
    cands = [{"ticker": t, "score": s} for t, s in (("AAA", 3), ("BBB", 2), ("CCC", 1))]
    monkeypatch.setattr(screen, "run_screen", lambda f, r: {"candidates": cands})

    def fake_committee(session_factory, router, ticker):
        with session_factory() as db:
            _thesis(db, ticker, lo=99.0, hi=100.0, stop=95.0)
            db.commit()
        return type("R", (), {"status": type("S", (), {"value": "done"})})()

    monkeypatch.setattr(committee_mod, "run_committee", fake_committee)
    with factory() as db:
        paper_broker.set_account(db, cash=1_000.0, equity=1_000.0)
        db.commit()
    monitor.maybe_auto_cycle(factory, None)
    with factory() as db:
        stored = db.get(SystemState, "last_auto_cycle").value["results"]
    assert stored["AAA"] == "done"
    assert stored["BBB"].startswith("skipped (no room")
    assert stored["CCC"].startswith("skipped (no room")
