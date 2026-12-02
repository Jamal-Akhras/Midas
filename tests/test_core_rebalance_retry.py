"""A core rebalance with a transiently rejected order (broker unreachable or
unfilled in time) is not finished: the month stays due and a later pass plans
again from current holdings, under the same bounded budget as orders that
raise. Terminal rejections end the rebalance as before."""

import math

import httpx
import pytest
from sqlalchemy import delete, select

from midas.config import settings
from midas.execution import paper_broker
from midas.models import (
    AuditEvent,
    Order,
    OrderSide,
    OrderStatus,
    PipelineRun,
    ResearchArtifact,
    SystemState,
    ThesisStatus,
    TradeThesis,
)
from midas.notify import brief, push
from midas.risk.engine import CASH_FILL_ALLOWANCE
from midas.strategy import core
from midas.tools import market_data
from midas.tools.registry import TOOLS
from tests.alpaca_fake import FakeAlpaca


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
    assert alerts[0].payload["attempts"] == core.MAX_REBALANCE_ATTEMPTS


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


def test_no_alert_while_a_retry_is_still_to_come(db, monkeypatch):
    _run_with(
        db,
        monkeypatch,
        lambda o: o.symbol == "BOLT" and _reject(o, transient=True) is not None,
    )
    core.run_rebalance(db, force=True)
    db.commit()
    assert _events(db, "ops.alert") == []


def _broker_on(monkeypatch):
    monkeypatch.setattr(settings, "alpaca_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_api_secret", "s")
    monkeypatch.setattr(settings, "alpaca_mirror_orders", True)
    monkeypatch.setattr(settings, "require_broker_fills", True)
    monkeypatch.setattr("time.sleep", lambda s: None)


def test_a_broker_outage_retries_instead_of_stamping_an_empty_month(db, monkeypatch):
    _broker_on(monkeypatch)

    def down(*a, **k):
        raise httpx.ConnectError("refused")

    for verb in ("post", "get", "delete"):
        monkeypatch.setattr(httpx, verb, down)
    result = core.run_rebalance(db)
    db.commit()
    assert result["status"] == "failed" and result["retry"] is True
    assert core.rebalance_due(db)
    assert core.core_positions(db) == []
    assert _events(db, "ops.alert") == []  # an outage is not an unresolved order


def _stub_mirror(monkeypatch, behaviour):
    """The mirror as a function of (order) -> fill tuple | None | exception."""

    def mirror(order):
        outcome = behaviour(order)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(paper_broker, "_mirror_to_alpaca", mirror)


def test_an_unresolved_order_is_looked_up_not_re_placed_when_a_sibling_is_transient(
    db, monkeypatch
):
    _broker_on(monkeypatch)
    state = {"pass": 1}

    def behaviour(order):
        if state["pass"] == 1 and order.symbol == "ACME":
            return paper_broker.BrokerOrderUnresolved("alp-ACME: live", "alp-ACME")
        if state["pass"] == 1 and order.symbol == "BOLT":
            return None  # transient
        return (100.0, f"alp-{order.symbol}-{state['pass']}", order.qty)

    _stub_mirror(monkeypatch, behaviour)
    first = core.run_rebalance(db)
    db.commit()
    assert first["status"] == "failed" and first["retry"] is True
    acme_first = db.scalar(select(Order).where(Order.symbol == "ACME"))
    assert acme_first is not None and paper_broker.is_unresolved(acme_first)

    # the broker did fill ACME after all
    late = {
        "id": "alp-ACME",
        "status": "filled",
        "filled_qty": str(acme_first.qty),
        "filled_avg_price": "100.0",
    }
    fake = FakeAlpaca(lookup=(200, late)).install(monkeypatch)
    state["pass"] = 2
    second = core.run_rebalance(db)
    db.commit()
    assert fake.lookup_params[0] == {"client_order_id": str(acme_first.id)}
    assert second["status"] == "failed"  # the stale plan's ACME order was held back
    held = {p.ticker: p.qty for p in core.core_positions(db)}
    assert held["ACME"] == pytest.approx(acme_first.qty)

    third = core.run_rebalance(db)
    db.commit()
    assert third["status"] in ("executed", "nothing_to_do")
    acme_fills = [
        o
        for o in db.scalars(
            select(Order).where(Order.symbol == "ACME", Order.side == OrderSide.buy)
        )
        if o.status == OrderStatus.filled
    ]
    assert len(acme_fills) == 1  # never bought twice
    assert not paper_broker.is_unresolved(acme_first)
    # the late-booked position hangs off a thesis a normal fill would leave
    position = next(p for p in core.core_positions(db) if p.ticker == "ACME")
    assert db.get(TradeThesis, position.thesis_id).status == ThesisStatus.executed


def _partial(state):
    def behaviour(o):
        share = state["share"] if o.symbol == "BOLT" else 1
        return (100.0, f"alp-{o.id}", round(o.qty * share, 3))

    return behaviour


def test_a_partial_buy_is_booked_short_and_the_remainder_is_retried(db, monkeypatch):
    plan = core.build_plan(db)
    bolt = next(o for o in plan.orders if o.ticker == "BOLT")
    state = {"share": 0.4}
    _stub_mirror(monkeypatch, _partial(state))
    first = core.run_rebalance(db)
    db.commit()
    assert first["status"] == "failed" and first["retry"] is True
    assert core.rebalance_due(db)
    held = {p.ticker: p.qty for p in core.core_positions(db)}
    assert held["BOLT"] == pytest.approx(round(bolt.qty * 0.4, 3))  # the filled quantity

    state["share"] = 1.0
    second = core.run_rebalance(db)
    db.commit()
    assert second["status"] == "executed" and not core.rebalance_due(db)
    held = {p.ticker: p.qty for p in core.core_positions(db)}
    assert held["BOLT"] == pytest.approx(bolt.qty, rel=0.02)  # the remainder came next pass


def test_a_partial_sell_leaves_the_rest_for_the_retry(db, monkeypatch):
    _sell_bolt_and_top_up_the_rest(db, monkeypatch)
    bolt_before = next(p.qty for p in core.core_positions(db) if p.ticker == "BOLT")
    state = {"share": 0.5}
    _stub_mirror(monkeypatch, _partial(state))
    first = core.run_rebalance(db)
    db.commit()
    assert first["status"] == "failed" and core.rebalance_due(db)
    bolt_left = next(p.qty for p in core.core_positions(db) if p.ticker == "BOLT")
    assert bolt_left == pytest.approx(bolt_before * 0.5, abs=0.002)

    state["share"] = 1.0
    core.run_rebalance(db)
    db.commit()
    assert all(p.ticker != "BOLT" for p in core.core_positions(db))  # sold in full


def _artifact(db):
    run = PipelineRun(kind="core_rebalance", ticker="")
    db.add(run)
    db.flush()
    artifact = ResearchArtifact(
        run_id=run.id,
        ticker="",
        agent_slug="core-book",
        artifact_type="core_plan",
        content={},
        version=1,
        model_used="deterministic-code",
        cost_usd=0.0,
    )
    db.add(artifact)
    db.flush()
    return artifact


def _planned(db, qty):
    from midas.tools.base import ToolContext

    quote = ToolContext(db, ticker="ACME").executor(TOOLS)("get_quote", {"ticker": "ACME"})
    price = float(quote["data"]["price"])
    return core.PlannedOrder("ACME", "buy", qty, price, 0.3, 0.0), price


def test_a_buy_one_cent_over_the_cash_is_capped_not_rejected(db):
    planned, price = _planned(db, qty=10.123456)
    cash = planned.qty * price - 0.01
    paper_broker.set_account(db, cash=cash, equity=100_000.0)
    report = core.ExecutionReport()
    core._buy_slice(db, _artifact(db), planned, {}, 1e9, "t", report)
    (order,) = report.orders
    spendable = cash * (1 - CASH_FILL_ALLOWANCE)
    expected = math.floor(spendable / price * 1000 + 1e-9) / 1000
    assert order.qty == expected and order.qty < planned.qty
    assert order.status == OrderStatus.filled and report.rejected == {}
    assert paper_broker.get_account(db)["cash"] >= 0


def test_a_buy_capped_below_the_minimum_is_skipped(db):
    planned, price = _planned(db, qty=10.0)
    paper_broker.set_account(db, cash=core.MIN_TRADE_USD - 1, equity=100_000.0)
    report = core.ExecutionReport()
    core._buy_slice(db, _artifact(db), planned, {}, 1e9, "t", report)
    assert report.orders == []
    skipped = _events(db, "core.skipped")
    assert skipped and "not enough paper cash" in skipped[0].summary


def test_a_buy_does_not_become_a_terminal_cash_rejection_when_the_quote_ticks_up(db):
    planned, price = _planned(db, qty=10.123456)
    # the plan was priced 0.1% under the quote that submit will see
    stale = core.PlannedOrder("ACME", "buy", planned.qty, price * 0.999, 0.3, 0.0)
    paper_broker.set_account(db, cash=planned.qty * stale.est_price - 0.01, equity=100_000.0)
    report = core.ExecutionReport()
    core._buy_slice(db, _artifact(db), stale, {}, 1e9, "t", report)
    (order,) = report.orders
    assert order.status == OrderStatus.filled and report.rejected == {}


def test_the_exhausted_alert_says_an_unresolved_order_may_still_be_live(db, monkeypatch):
    _broker_on(monkeypatch)
    state = {"first": True}

    def behaviour(order):
        if order.symbol == "ACME" and state["first"]:
            state["first"] = False
            return paper_broker.BrokerOrderUnresolved("alp-ACME: live", "alp-ACME")
        if order.symbol == "BOLT":
            return None
        return (100.0, f"alp-{order.id}", order.qty)

    _stub_mirror(monkeypatch, behaviour)
    FakeAlpaca(lookup=(500, {})).install(monkeypatch)  # the broker cannot be read
    for _ in range(core.MAX_REBALANCE_ATTEMPTS):
        core.run_rebalance(db, force=True)
        db.commit()
    assert not core.rebalance_due(db)
    alerts = [a for a in _events(db, "ops.alert") if "gave up" in a.summary]
    assert len(alerts) == 1
    summary = alerts[0].summary
    assert "MAY STILL BE LIVE" in summary and "ACME" in summary
    assert "never filled: BOLT" in summary and "never filled: ACME" not in summary
    assert set(alerts[0].payload["unresolved"]) == {"ACME"}


def test_a_401_makes_the_rebalance_retry_with_one_alert(db, monkeypatch):
    _broker_on(monkeypatch)
    FakeAlpaca(post=(401, {"code": 40110000, "message": "request is not authorized"})).install(
        monkeypatch
    )
    result = core.run_rebalance(db)
    db.commit()
    assert result["status"] == "failed" and result["retry"] is True
    assert core.rebalance_due(db) and core.core_positions(db) == []
    alerts = _events(db, "ops.alert")
    assert len(alerts) == 1 and "401" in alerts[0].summary


def test_a_rebalance_stops_starting_orders_once_its_wait_budget_is_spent(db, monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(core.time, "monotonic", lambda: clock["t"])
    real_submit = paper_broker.submit

    def slow(session, order):
        clock["t"] += core.REBALANCE_WAIT_BUDGET_S + 1  # the first order waited out the budget
        return real_submit(session, order)

    monkeypatch.setattr(paper_broker, "submit", slow)
    result = core.run_rebalance(db, force=True)
    db.commit()
    assert result["status"] == "failed" and result["retry"] is True
    assert len(core.core_positions(db)) == 1  # one order placed, the rest deferred
    assert core.rebalance_due(db)
    deferred = _events(db, "core.deferred")
    assert len(deferred) == 1 and len(deferred[0].payload["deferred"]) == 2
    assert all(t in deferred[0].summary for t in deferred[0].payload["deferred"])
    assert "wait budget" in deferred[0].summary
    executed = _events(db, "core.executed")[0]
    assert set(executed.payload["transient"]) == set(deferred[0].payload["deferred"])
