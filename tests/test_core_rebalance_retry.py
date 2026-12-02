"""A core rebalance with a transiently rejected order (broker unreachable or
unfilled in time) is not finished: the month stays due and a later pass plans
again from current holdings, under the same bounded budget as orders that
raise. Terminal rejections end the rebalance as before."""

import pytest
from sqlalchemy import delete, select

from midas.config import settings
from midas.execution import paper_broker
from midas.models import AuditEvent, Order, OrderSide, OrderStatus, SystemState
from midas.notify import brief, push
from midas.strategy import core
from midas.tools import market_data
from midas.tools.registry import TOOLS


@pytest.fixture(autouse=True)
def core_settings(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "autonomy_level", 1)
    monkeypatch.setattr(settings, "core_enabled", True)
    monkeypatch.setattr(settings, "core_universe", "ACME,BOLT,DUNE")
    monkeypatch.setattr(settings, "core_allocation_pct", 60.0)
    monkeypatch.setattr(settings, "core_trend_window", 20)
    monkeypatch.setattr(settings, "fractional_shares", True)


def _events(db, event_type):
    return list(db.scalars(select(AuditEvent).where(AuditEvent.event_type == event_type)))


def _reject(order, *, transient):
    order.status = OrderStatus.rejected
    order.error = "broker fill unavailable ... will retry next pass"
    if transient:
        paper_broker._mark_transient(order)
    return order


def _sell_bolt_and_top_up_the_rest(db, monkeypatch):
    """Month one done; in month two BOLT trends down (a sell) and spare cash
    lets the other two slices top up (buys)."""
    core.run_rebalance(db, force=True)
    db.commit()
    account = paper_broker.get_account(db)
    paper_broker.set_account(db, cash=account["cash"] + 50_000, equity=account["equity"] + 50_000)
    real_bars = market_data.get_daily_bars

    def falling_bolt(ticker, days=60, adjustment="split"):
        result = real_bars(ticker, days, adjustment)
        if ticker == "BOLT":
            for i, bar in enumerate(result.data):
                bar["close"] = 100.0 - i
        return result

    monkeypatch.setattr(TOOLS["get_daily_bars"], "fn", falling_bolt)
    db.execute(delete(SystemState).where(SystemState.key == core.LAST_REBALANCE_KEY))
    db.commit()
    assert core.rebalance_due(db)
    plan = core.build_plan(db)
    assert {o.side for o in plan.orders} == {"buy", "sell"}
    return plan


def _run_with(db, monkeypatch, reject):
    """run_rebalance with `reject(order)` deciding which orders the broker
    layer refuses; everything else fills as normal."""
    real_submit = paper_broker.submit

    def submit(session, order):
        if reject(order):
            return order
        return real_submit(session, order)

    monkeypatch.setattr(paper_broker, "submit", submit)


def test_a_transient_rejection_leaves_the_month_due_and_the_retry_places_only_the_buy(
    db, monkeypatch
):
    plan = _sell_bolt_and_top_up_the_rest(db, monkeypatch)
    buy = next(o for o in plan.orders if o.side == "buy")
    before = db.scalars(select(Order)).all()
    seen = {o.id for o in before}

    state = {"reject": True}
    _run_with(
        db,
        monkeypatch,
        lambda o: (
            state["reject"] and o.symbol == buy.ticker and _reject(o, transient=True) is not None
        ),
    )
    first = core.run_rebalance(db)
    db.commit()
    assert first["status"] == "failed" and first["retry"] is True and first["attempts"] == 1
    assert core.rebalance_due(db)  # the month is NOT stamped
    first_orders = [o for o in db.scalars(select(Order)).all() if o.id not in seen]
    assert any(o.side == OrderSide.sell and o.status == OrderStatus.filled for o in first_orders)
    assert any(o.symbol == buy.ticker and o.status == OrderStatus.rejected for o in first_orders)

    state["reject"] = False  # the broker is back
    seen |= {o.id for o in first_orders}
    second = core.run_rebalance(db)
    db.commit()
    assert second["status"] == "executed"
    assert not core.rebalance_due(db)
    second_orders = [o for o in db.scalars(select(Order)).all() if o.id not in seen]
    assert second_orders, "the retry placed nothing"
    assert all(o.side == OrderSide.buy for o in second_orders)  # the sell is not repeated
    assert all(o.status == OrderStatus.filled for o in second_orders)
    assert buy.ticker in {o.symbol for o in second_orders}


def test_a_terminal_rejection_still_ends_the_rebalance(db, monkeypatch):
    _run_with(
        db,
        monkeypatch,
        lambda o: o.symbol == "BOLT" and _reject(o, transient=False) is not None,
    )
    result = core.run_rebalance(db, force=True)
    db.commit()
    assert result["status"] == "executed" and set(result["rejected"]) == {"BOLT"}
    assert not core.rebalance_due(db)
    assert db.get(SystemState, core.ATTEMPTS_KEY) is None


def test_a_spent_budget_stamps_the_month_and_alerts_with_the_unfilled_orders(db, monkeypatch):
    _run_with(
        db,
        monkeypatch,
        lambda o: o.symbol == "BOLT" and _reject(o, transient=True) is not None,
    )
    results = []
    for _ in range(core.MAX_REBALANCE_ATTEMPTS):
        results.append(core.run_rebalance(db, force=True))
        db.commit()
    assert [r["attempts"] for r in results] == [1, 2, 3]
    assert [r["retry"] for r in results] == [True, True, False]
    assert not core.rebalance_due(db)  # stamped on the last pass
    alerts = _events(db, "ops.alert")
    assert len(alerts) == 1
    assert "BOLT" in alerts[0].summary and "never filled" in alerts[0].summary
    assert alerts[0].payload["unfilled"] == {"BOLT": results[-1]["rejected"]["BOLT"]}
    assert alerts[0].event_type in push.PUSH_TYPES
    assert alerts[0].event_type in brief.ALERT_TYPES
    # no alert while a retry is still to come
    assert len(_events(db, "core.failed")) == 0


def test_raised_orders_and_transient_rejections_share_one_budget(db, monkeypatch):
    real_submit = paper_broker.submit
    calls = {"n": 0}

    def submit(session, order):
        if order.symbol == "BOLT":
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("quote feed down")
            return _reject(order, transient=True)
        return real_submit(session, order)

    monkeypatch.setattr(paper_broker, "submit", submit)
    attempts = [core.run_rebalance(db, force=True)["attempts"] for _ in range(3)]
    db.commit()
    assert attempts == [1, 2, 3]
    assert not core.rebalance_due(db)
    alert = _events(db, "ops.alert")
    assert len(alert) == 1 and "BOLT" in alert[0].summary
