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
    with pytest.raises(executor.ExecutionRefused, match="cash_cap"):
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
