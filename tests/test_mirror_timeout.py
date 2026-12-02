"""The Alpaca mirror must never leave an order live behind a 'rejected' ledger
row, and must not report 'nothing held' when it cannot know. It cancels what
timed out and reads the final state; books a fill that landed first (or a
partial fill); looks an order up by client id when a submit's outcome is
unknown; treats a plain outage as transient; and flags an order it cannot
resolve so that nothing new is placed in that symbol until the broker has been
asked what became of it."""

import httpx
import pytest
from sqlalchemy import select

from midas.config import settings
from midas.execution import paper_broker as pb
from midas.models import (
    AuditEvent,
    Direction,
    Instrument,
    Order,
    OrderReason,
    OrderSide,
    OrderStatus,
    PipelineRun,
    Position,
    ResearchArtifact,
    RunKind,
    ThesisStatus,
    TradeThesis,
)
from tests.alpaca_fake import CANCELED, FILLED, NEW, FakeAlpaca


def _order(db, *, qty=10, limit_price=None, side=OrderSide.buy, ticker="SPY"):
    run = PipelineRun(kind=RunKind.committee, ticker=ticker)
    db.add(run)
    db.flush()
    art = ResearchArtifact(
        run_id=run.id, ticker=ticker, agent_slug="x", artifact_type="verdict", content={}
    )
    db.add(art)
    db.flush()
    thesis = TradeThesis(
        run_id=run.id,
        verdict_artifact_id=art.id,
        ticker=ticker,
        direction=Direction.bullish,
        instrument=Instrument.shares,
        entry_zone_low=1,
        entry_zone_high=999,
        stop_price=1,
        status=ThesisStatus.approved,
    )
    db.add(thesis)
    db.flush()
    order = Order(
        thesis_id=thesis.id,
        side=side,
        instrument=Instrument.shares,
        symbol=ticker,
        qty=qty,
        limit_price=limit_price,
        reason=OrderReason.entry,
        status=OrderStatus.approved,
    )
    db.add(order)
    db.flush()
    return order


@pytest.fixture(autouse=True)
def mirror_on(monkeypatch):
    monkeypatch.setattr(settings, "alpaca_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_api_secret", "s")
    monkeypatch.setattr(settings, "alpaca_mirror_orders", True)
    monkeypatch.setattr(settings, "require_broker_fills", True)
    monkeypatch.setattr(pb, "mark_price", lambda db, o: 100.0)


def _events(db, event_type):
    return list(db.scalars(select(AuditEvent).where(AuditEvent.event_type == event_type)))


# ---------- cancel and settle ----------


def test_unfilled_order_is_cancelled_and_confirmed_dead(db, monkeypatch):
    fake = FakeAlpaca([NEW], after_delete=CANCELED).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) is None
    assert "DELETE" in fake.verbs()
    assert fake.verbs()[-1] == "GET"  # the last word is a read, not the cancel


def test_an_accepted_cancel_is_not_proof_of_cancellation(db, monkeypatch):
    # DELETE answers 204 ('request accepted') yet the order is still live
    # afterwards: without the confirming read this would report 'unfilled'
    fake = FakeAlpaca([NEW], after_delete=NEW).install(monkeypatch)
    with pytest.raises(pb.BrokerOrderUnresolved) as raised:
        pb._mirror_to_alpaca(_order(db))
    assert raised.value.alpaca_id == "alp-1"
    assert fake.verbs().count("DELETE") == pb.SETTLE_TRIES  # re-sent while live


def test_a_fill_that_lands_during_the_cancel_is_a_fill(db, monkeypatch):
    # filled between the last poll and the DELETE, which Alpaca refuses (422)
    FakeAlpaca([NEW], after_delete=FILLED, delete_statuses=422).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.5, "alp-1", 10.0)


def test_pending_cancel_is_live_and_is_read_until_it_resolves(db, monkeypatch):
    pending = {"status": "pending_cancel", "filled_qty": "0"}
    fake = FakeAlpaca([NEW], after_delete=[pending, pending, FILLED]).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.5, "alp-1", 10.0)
    assert fake.verbs().count("DELETE") == 1  # not re-sent while pending_cancel


def test_pending_cancel_that_ends_canceled_is_unfilled(db, monkeypatch):
    pending = {"status": "pending_cancel", "filled_qty": "0"}
    FakeAlpaca([NEW], after_delete=[pending, CANCELED]).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) is None


def test_a_cancel_that_fails_is_sent_again(db, monkeypatch):
    fake = FakeAlpaca([NEW], after_delete=[NEW, CANCELED], delete_statuses=[429, 204]).install(
        monkeypatch
    )
    assert pb._mirror_to_alpaca(_order(db)) is None
    assert fake.verbs().count("DELETE") == 2


def test_a_partial_fill_before_the_cancel_is_booked_at_the_filled_quantity(db, monkeypatch):
    partial = {"status": "canceled", "filled_qty": "4", "filled_avg_price": "100.25"}
    FakeAlpaca([NEW], after_delete=partial).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.25, "alp-1", 4.0)


def test_a_failed_cancel_with_the_order_still_live_is_unresolved(db, monkeypatch):
    FakeAlpaca([NEW], delete_raises=True).install(monkeypatch)
    with pytest.raises(pb.BrokerOrderUnresolved):
        pb._mirror_to_alpaca(_order(db))


def test_an_error_while_polling_still_cancels_the_order(db, monkeypatch):
    fake = FakeAlpaca([NEW, httpx.ReadTimeout("slow")], after_delete=CANCELED).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) is None
    assert "DELETE" in fake.verbs()


# ---------- submit outcomes ----------


def test_a_plain_outage_is_transient_not_unresolved(db, monkeypatch):
    fake = FakeAlpaca(post=httpx.ConnectError("refused")).install(monkeypatch)
    order = _order(db)
    assert pb._mirror_to_alpaca(order) is None  # no raise
    assert fake.verbs() == ["POST"]  # the request never left: no lookup
    pb.submit(db, order)
    assert order.status == OrderStatus.rejected and pb.is_transient_rejection(order)
    assert not pb.is_unresolved(order)


def test_a_connect_timeout_is_transient_with_no_lookup(db, monkeypatch):
    fake = FakeAlpaca(post=httpx.ConnectTimeout("slow")).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) is None
    assert fake.verbs() == ["POST"]


def test_a_read_timeout_on_submit_looks_the_order_up_and_settles_it(db, monkeypatch):
    # the order reached Alpaca; the answer did not come back
    fake = FakeAlpaca(
        [FILLED], post=httpx.ReadTimeout("slow"), lookup=(200, {"id": "alp-9"})
    ).install(monkeypatch)
    order = _order(db)
    assert pb._mirror_to_alpaca(order) == (100.5, "alp-9", 10.0)
    assert fake.lookup_params == [{"client_order_id": str(order.id)}]
    assert fake.verbs()[:2] == ["POST", "LOOKUP"]


def test_a_gateway_error_on_submit_looks_the_order_up(db, monkeypatch):
    fake = FakeAlpaca(
        [FILLED], post=(504, "gateway timeout"), lookup=(200, {"id": "alp-9"})
    ).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.5, "alp-9", 10.0)
    assert fake.verbs()[:2] == ["POST", "LOOKUP"]


def test_a_gateway_error_with_no_such_order_yet_is_unresolved_not_transient(db, monkeypatch):
    fake = FakeAlpaca(post=(502, "bad gateway")).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert fake.verbs().count("LOOKUP") == pb.LOOKUP_TRIES
    # the 502 may have followed an accepted order that registers a moment later
    assert pb.is_unresolved(order) and not pb.is_transient_rejection(order)


def test_a_gateway_error_whose_lookup_also_fails_is_unresolved(db, monkeypatch):
    FakeAlpaca(post=(502, "bad gateway"), lookup=(500, {})).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert pb.is_unresolved(order) and not pb.is_transient_rejection(order)


def test_an_unparsable_success_body_looks_the_order_up(db, monkeypatch):
    fake = FakeAlpaca(
        [FILLED], post=(200, "<html>oops</html>"), lookup=(200, {"id": "alp-9"})
    ).install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.5, "alp-9", 10.0)
    assert "LOOKUP" in fake.verbs()


def test_a_4xx_is_a_plain_rejection_with_no_lookup(db, monkeypatch):
    body = {"code": 40310000, "message": "insufficient buying power"}
    fake = FakeAlpaca(post=(403, body)).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert fake.verbs() == ["POST"]
    assert order.status == OrderStatus.rejected and "403" in order.error
    assert not pb.is_retryable_rejection(order)  # deterministic: not retried


def test_a_429_is_transient_with_no_lookup(db, monkeypatch):
    fake = FakeAlpaca(post=(429, {})).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert fake.verbs() == ["POST"] and pb.is_transient_rejection(order)


def test_limit_orders_go_out_as_limit_and_fractional_ones_as_market(db, monkeypatch):
    fake = FakeAlpaca([FILLED]).install(monkeypatch)
    pb._mirror_to_alpaca(_order(db, qty=10, limit_price=101.234))
    assert fake.posted[0]["type"] == "limit" and fake.posted[0]["limit_price"] == "101.23"
    pb._mirror_to_alpaca(_order(db, qty=1.5, limit_price=101.234))
    assert fake.posted[1]["type"] == "market" and "limit_price" not in fake.posted[1]
    assert fake.posted[1]["qty"] == "1.5"


# ---------- the lookup itself ----------


def test_lookup_returns_the_id_for_the_client_order_id(monkeypatch):
    fake = FakeAlpaca(lookup=(200, {"id": "alp-7"})).install(monkeypatch)
    assert pb._lookup_alpaca_id("https://x", "cid-1") == "alp-7"
    assert fake.lookup_params == [{"client_order_id": "cid-1"}]


def test_lookup_retries_a_404_before_concluding_absent(monkeypatch):
    fake = FakeAlpaca(lookup=[(404, {}), (404, {}), (200, {"id": "alp-7"})]).install(monkeypatch)
    assert pb._lookup_alpaca_id("https://x", "cid-1") == "alp-7"  # registered late
    assert fake.verbs().count("LOOKUP") == 3


def test_lookup_is_absent_only_after_every_try_says_404(monkeypatch):
    fake = FakeAlpaca(lookup=(404, {})).install(monkeypatch)
    assert pb._lookup_alpaca_id("https://x", "cid-1") is None
    assert fake.verbs().count("LOOKUP") == pb.LOOKUP_TRIES


def test_lookup_that_cannot_be_read_is_unresolved(monkeypatch):
    FakeAlpaca(lookup=httpx.ReadTimeout("slow")).install(monkeypatch)
    with pytest.raises(pb.BrokerOrderUnresolved):
        pb._lookup_alpaca_id("https://x", "cid-1")


# ---------- partial fills reach the ledger ----------


def test_partial_fill_books_order_cash_and_position(db, monkeypatch):
    partial = {"status": "canceled", "filled_qty": "4", "filled_avg_price": "100.25"}
    FakeAlpaca([NEW], after_delete=partial).install(monkeypatch)
    order = _order(db)
    cash0 = pb.get_account(db)["cash"]
    pb.submit(db, order)
    assert order.status == OrderStatus.filled and order.qty == 4.0
    assert order.filled_price == 100.25 and order.alpaca_order_id == "alp-1"
    assert pb.get_account(db)["cash"] == pytest.approx(cash0 - 4 * 100.25, abs=0.005)
    thesis = db.get(TradeThesis, order.thesis_id)
    position = pb.apply_fill_to_position(db, order, thesis)
    assert position.qty == 4.0
    filled = _events(db, "order.filled")
    assert filled[0].payload["requested_qty"] == 10


# ---------- unresolved orders ----------


def _unresolved(db, monkeypatch, ticker="SPY", **kwargs):
    """Leave an order unresolved: it timed out and the cancel never took."""
    fake = FakeAlpaca([NEW], delete_raises=True, **kwargs).install(monkeypatch)
    order = _order(db, ticker=ticker)
    pb.submit(db, order)
    assert pb.is_unresolved(order)
    return order, fake


def test_an_unresolved_order_is_flagged_on_its_row_and_alerts_once(db, monkeypatch):
    order, _ = _unresolved(db, monkeypatch)
    assert order.status == OrderStatus.rejected
    assert order.risk_check["client_order_id"] == str(order.id)
    assert order.risk_check["alpaca_order_id"] == "alp-1" == order.alpaca_order_id
    assert not pb.is_transient_rejection(order)
    assert pb.is_retryable_rejection(order)  # safe to re-plan: the gate guards it
    assert len(_events(db, "ops.alert")) == 1


def test_a_late_fill_is_booked_before_the_next_order_in_the_symbol(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    cash0 = pb.get_account(db)["cash"]
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "99.5"}
    fake = FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)

    new = _order(db)
    pb.submit(db, new)

    assert fake.lookup_params[0] == {"client_order_id": str(old.id)}
    assert "POST" not in fake.verbs()  # nothing new was sent
    assert new.status == OrderStatus.rejected and pb.is_transient_rejection(new)
    assert old.status == OrderStatus.filled and old.qty == 10 and old.filled_price == 99.5
    assert old.alpaca_order_id == "alp-1" and old.broker.value == "alpaca_paper"
    assert not pb.is_unresolved(old)
    assert pb.get_account(db)["cash"] == pytest.approx(cash0 - 995.0, abs=0.005)
    position = db.scalar(select(Position).where(Position.thesis_id == old.thesis_id))
    assert position is not None and position.qty == 10
    # the ledger now matches the broker: reconciliation sees the order
    result = pb.reconcile_mirrored_orders(
        db, alpaca_orders=[{"client_order_id": str(old.id), **late}]
    )
    assert result["matched"] == 1 and result["mismatched"] == 0


def test_a_dead_unresolved_order_is_cleared_and_the_next_order_goes_out(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    dead = {"id": "alp-1", "status": "canceled", "filled_qty": "0"}
    fake = FakeAlpaca([FILLED], lookup=(200, dead)).install(monkeypatch)
    new = _order(db)
    pb.submit(db, new)
    assert not pb.is_unresolved(old) and old.status == OrderStatus.rejected
    assert "POST" in fake.verbs() and new.status == OrderStatus.filled


def test_an_order_alpaca_never_saw_is_cleared(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    fake = FakeAlpaca([FILLED], lookup=(404, {})).install(monkeypatch)
    new = _order(db)
    pb.submit(db, new)
    assert not pb.is_unresolved(old) and new.status == OrderStatus.filled
    assert "POST" in fake.verbs()


def test_a_still_live_unresolved_order_blocks_the_symbol_without_a_new_alert(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    live = {"id": "alp-1", "status": "new", "filled_qty": "0"}
    fake = FakeAlpaca([NEW], after_delete=NEW, lookup=(200, live), delete_raises=True).install(
        monkeypatch
    )
    alerts_before = len(_events(db, "ops.alert"))
    new = _order(db)
    pb.submit(db, new)
    assert "POST" not in fake.verbs()
    assert new.status == OrderStatus.rejected and "still unresolved" in new.error
    assert pb.is_unresolved(old)  # kept for the next look
    assert len(_events(db, "ops.alert")) == alerts_before


def test_an_unreadable_lookup_blocks_the_symbol(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    fake = FakeAlpaca([NEW], lookup=(500, {})).install(monkeypatch)
    new = _order(db)
    pb.submit(db, new)
    assert "POST" not in fake.verbs() and pb.is_unresolved(old)
    assert new.status == OrderStatus.rejected


def test_the_guard_only_applies_to_the_unresolved_symbol(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    fake = FakeAlpaca([FILLED], lookup=httpx.ReadTimeout("slow")).install(monkeypatch)
    other = _order(db, ticker="QQQ")
    pb.submit(db, other)
    assert other.status == OrderStatus.filled and "LOOKUP" not in fake.verbs()
    assert pb.is_unresolved(old)


# ---------- the guard runs before every other check ----------


def test_a_limit_refusal_does_not_skip_the_look_at_the_unresolved_order(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "99.5"}
    fake = FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)
    new = _order(db, limit_price=99.0)  # the mark is 100: the limit would refuse it
    pb.submit(db, new)
    assert fake.lookup_params == [{"client_order_id": str(old.id)}]
    assert old.status == OrderStatus.filled and not pb.is_unresolved(old)
    assert db.scalar(select(Position).where(Position.thesis_id == old.thesis_id)) is not None


def test_a_cash_refusal_does_not_skip_the_look_at_the_unresolved_order(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "99.5"}
    fake = FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)
    new = _order(db, qty=10_000_000)  # far more than the paper cash
    pb.submit(db, new)
    assert fake.lookup_params == [{"client_order_id": str(old.id)}]
    assert old.status == OrderStatus.filled


# ---------- a late sell ----------


def test_a_late_sell_closes_the_position_once_and_credits_the_cash(db, monkeypatch):
    FakeAlpaca([FILLED]).install(monkeypatch)
    buy = _order(db)
    pb.submit(db, buy)
    thesis = db.get(TradeThesis, buy.thesis_id)
    position = pb.apply_fill_to_position(db, buy, thesis)

    def sell():
        o = Order(
            thesis_id=thesis.id,
            position_id=position.id,
            side=OrderSide.sell,
            instrument=Instrument.shares,
            symbol="SPY",
            qty=10,
            reason=OrderReason.exit,
            status=OrderStatus.approved,
        )
        db.add(o)
        db.flush()
        return o

    FakeAlpaca([NEW], delete_raises=True).install(monkeypatch)
    first = sell()
    pb.submit(db, first)
    assert pb.is_unresolved(first) and position.status.value == "open"
    cash0 = pb.get_account(db)["cash"]

    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "101"}
    fake = FakeAlpaca([FILLED], lookup=(200, late)).install(monkeypatch)
    second = sell()
    pb.submit(db, second)
    assert "POST" not in fake.verbs() and second.status == OrderStatus.rejected
    assert position.status.value == "closed" and position.qty == 0
    assert pb.get_account(db)["cash"] == pytest.approx(cash0 + 1010)
    assert first.status == OrderStatus.filled and first.filled_price == 101


# ---------- dating, thesis ----------


def test_a_late_fill_carries_the_brokers_fill_time(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    late = {
        "id": "alp-1",
        "status": "filled",
        "filled_qty": "10",
        "filled_avg_price": "99.5",
        "filled_at": "2026-11-03T15:00:00.123456789Z",
    }
    FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)
    pb.submit(db, _order(db))
    assert old.filled_at.replace(tzinfo=None).isoformat() == "2026-11-03T15:00:00.123456"


def test_an_immediate_fill_is_still_dated_now(db, monkeypatch):
    from midas.models import utcnow

    FakeAlpaca([FILLED]).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert abs((utcnow() - order.filled_at.replace(tzinfo=utcnow().tzinfo)).total_seconds()) < 60


def test_a_late_buy_restores_a_core_thesis_that_was_rejected(db, monkeypatch):
    from midas.models import CORE_BOOK

    old, _ = _unresolved(db, monkeypatch)
    thesis = db.get(TradeThesis, old.thesis_id)
    thesis.book = CORE_BOOK
    thesis.status = ThesisStatus.rejected  # what a core buy that looked unfilled leaves
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "99.5"}
    FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)
    pb.submit(db, _order(db))
    assert thesis.status == ThesisStatus.executed


def test_a_swing_thesis_the_operator_rejected_stays_rejected(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    thesis = db.get(TradeThesis, old.thesis_id)
    thesis.status = ThesisStatus.rejected
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "99.5"}
    FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)
    pb.submit(db, _order(db))
    assert thesis.status == ThesisStatus.rejected  # only a core buy's own rejection is undone


# ---------- 401 ----------


def test_a_401_is_retried_and_alerts_once_per_pass(db, monkeypatch):
    body = {"code": 40110000, "message": "request is not authorized"}
    fake = FakeAlpaca(post=(401, body)).install(monkeypatch)
    orders = [_order(db, ticker=t) for t in ("SPY", "QQQ", "IWM")]
    for order in orders:
        pb.submit(db, order)
    assert all(pb.is_transient_rejection(o) for o in orders)
    assert fake.verbs().count("LOOKUP") == 0
    alerts = _events(db, "ops.alert")
    assert len(alerts) == 1 and "credentials" in alerts[0].summary and "401" in alerts[0].summary


def test_a_403_stays_a_terminal_refusal(db, monkeypatch):
    FakeAlpaca(post=(403, {"code": 40310000, "message": "forbidden"})).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert not pb.is_retryable_rejection(order) and _events(db, "ops.alert") == []


# ---------- the sweep ----------


def test_the_sweep_books_a_late_fill_without_any_new_order(db, monkeypatch):
    old, _ = _unresolved(db, monkeypatch)
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "99.5"}
    FakeAlpaca([NEW], lookup=(200, late)).install(monkeypatch)
    assert pb.sweep_unresolved(db) == {"checked": 1, "settled": 1}
    assert old.status == OrderStatus.filled and not pb.is_unresolved(old)
    assert db.scalar(select(Position).where(Position.thesis_id == old.thesis_id)) is not None
    assert pb.sweep_unresolved(db) == {"checked": 0, "settled": 0}  # nothing left to look at


def test_the_sweep_clears_a_dead_order_and_leaves_an_unreadable_one(db, monkeypatch):
    dead_order, _ = _unresolved(db, monkeypatch)
    live_order, _ = _unresolved(db, monkeypatch, ticker="QQQ")
    dead = {"id": "alp-1", "status": "canceled", "filled_qty": "0"}
    FakeAlpaca([NEW], lookup=[(200, dead)] + [(500, {})] * pb.LOOKUP_TRIES).install(monkeypatch)
    result = pb.sweep_unresolved(db)
    assert result == {"checked": 2, "settled": 1}
    assert [pb.is_unresolved(dead_order), pb.is_unresolved(live_order)].count(True) == 1


def test_the_sweep_is_bounded(db, monkeypatch):
    for n in range(pb.SWEEP_MAX_ORDERS + 2):
        _unresolved(db, monkeypatch, ticker=f"T{n}")
    fake = FakeAlpaca([NEW], lookup=(404, {})).install(monkeypatch)
    assert pb.sweep_unresolved(db)["checked"] == pb.SWEEP_MAX_ORDERS
    assert fake.verbs().count("LOOKUP") == pb.SWEEP_MAX_ORDERS * pb.LOOKUP_TRIES


def test_the_sweep_does_nothing_without_broker_keys(db, monkeypatch):
    _unresolved(db, monkeypatch)
    monkeypatch.setattr(settings, "alpaca_mirror_orders", False)
    assert pb.sweep_unresolved(db) == {"checked": 0, "settled": 0}


# ---------- time bound, composed ----------


def test_the_composed_worst_case_stays_inside_the_pass_lock():
    from midas.scheduler.monitor import PASS_LOCK_TTL_MINUTES
    from midas.strategy import core

    lock = PASS_LOCK_TTL_MINUTES * 60
    one = pb.worst_case_order_with_resolver_s()  # resolver, then the order itself
    # rebuilt from the request-level constants, not read back from the figure
    request = pb.HTTP_CONNECT_S + pb.HTTP_READ_S + pb.HTTP_WRITE_S + pb.HTTP_POOL_S
    submit = pb.HTTP_CONNECT_S + pb.SUBMIT_READ_S + pb.HTTP_WRITE_S + pb.HTTP_POOL_S
    lookup = pb.LOOKUP_TRIES * request + (pb.LOOKUP_TRIES - 1) * pb.LOOKUP_PAUSE_S
    settle = pb.SETTLE_TRIES * (2 * request + 1)
    assert one == submit + lookup + pb.POLL_TRIES * (1 + request) + settle + lookup + settle
    assert (request, submit, one) == (7, 14, 244)
    # unbounded, six such orders would not fit comfortably; the wait budget is what fixes that
    assert 6 * one > 0.5 * lock
    assert core.worst_case_rebalance_wait_s(6) == core.REBALANCE_WAIT_BUDGET_S + one
    assert core.worst_case_rebalance_wait_s(6) < 0.6 * lock
    assert 0.3 * lock > pb.SWEEP_MAX_ORDERS * pb.RESOLVER_WORST_CASE_S


# ---------- a slow submit that registers late ----------


def test_a_slow_submit_is_given_ten_seconds_to_read_and_the_rest_three(db, monkeypatch):
    fake = FakeAlpaca([FILLED]).install(monkeypatch)
    pb._mirror_to_alpaca(_order(db))
    assert fake.post_timeouts[0].read == 10
    assert (fake.post_timeouts[0].connect, fake.post_timeouts[0].write) == (2, 1)


def test_a_slow_submit_then_an_absent_lookup_is_unresolved_and_blocks_the_symbol(db, monkeypatch):
    FakeAlpaca(post=httpx.ReadTimeout("slow"), lookup=(404, {})).install(monkeypatch)
    first = _order(db)
    pb.submit(db, first)
    assert pb.is_unresolved(first) and not pb.is_transient_rejection(first)
    assert first.risk_check["client_order_id"] == str(first.id)

    # the order registers at the broker a moment later and fills
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "100"}
    fake2 = FakeAlpaca([FILLED], lookup=(200, late)).install(monkeypatch)
    second = _order(db)
    pb.submit(db, second)
    assert "POST" not in fake2.verbs()  # not bought twice
    assert first.status == OrderStatus.filled and second.status == OrderStatus.rejected


def test_the_sweep_clears_a_slow_submit_that_never_appears(db, monkeypatch):
    FakeAlpaca(post=httpx.ReadTimeout("slow"), lookup=(404, {})).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert pb.is_unresolved(order)
    FakeAlpaca(lookup=(404, {})).install(monkeypatch)
    assert pb.sweep_unresolved(db) == {"checked": 1, "settled": 1}
    assert not pb.is_unresolved(order)


def test_a_connect_failure_is_still_concluded_without_a_flag(db, monkeypatch):
    FakeAlpaca(post=httpx.ConnectError("refused")).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert pb.is_transient_rejection(order) and not pb.is_unresolved(order)


# ---------- the sweep rotates ----------


def test_the_sweep_checks_the_least_recently_checked_first(db, monkeypatch):
    for n in range(pb.SWEEP_MAX_ORDERS + 1):
        _unresolved(db, monkeypatch, ticker=f"T{n}")
    fake = FakeAlpaca([NEW], lookup=(500, {})).install(monkeypatch)  # all stay unreadable
    seen: list[set] = []
    for _ in range(2):
        before = len(fake.lookup_params)
        pb.sweep_unresolved(db)
        seen.append({p["client_order_id"] for p in fake.lookup_params[before:]})
    assert len(seen[0]) == pb.SWEEP_MAX_ORDERS
    assert len(seen[0] | seen[1]) == pb.SWEEP_MAX_ORDERS + 1  # the fourth was not starved


# ---------- a late sell on a position closed another way ----------


def test_a_late_sell_on_an_already_closed_position_alerts_and_does_not_close_it_again(
    db, monkeypatch
):
    from midas.models import PositionStatus

    FakeAlpaca([FILLED]).install(monkeypatch)
    buy = _order(db)
    pb.submit(db, buy)
    thesis = db.get(TradeThesis, buy.thesis_id)
    position = pb.apply_fill_to_position(db, buy, thesis)
    FakeAlpaca([NEW], delete_raises=True).install(monkeypatch)
    sell = Order(
        thesis_id=thesis.id,
        position_id=position.id,
        side=OrderSide.sell,
        instrument=Instrument.shares,
        symbol="SPY",
        qty=10,
        reason=OrderReason.exit,
        status=OrderStatus.approved,
    )
    db.add(sell)
    db.flush()
    pb.submit(db, sell)
    assert pb.is_unresolved(sell)
    position.qty, position.status = 0.0, PositionStatus.closed  # closed another way
    cash0 = pb.get_account(db)["cash"]
    late = {"id": "alp-1", "status": "filled", "filled_qty": "10", "filled_avg_price": "101"}
    FakeAlpaca(lookup=(200, late)).install(monkeypatch)
    pb.sweep_unresolved(db)
    assert sell.status == OrderStatus.filled
    assert pb.get_account(db)["cash"] == pytest.approx(cash0 + 1010)  # the broker's cash changed
    assert _events(db, "position.closed") == []
    alerts = [a for a in _events(db, "ops.alert") if "DISAGREE" in a.summary]
    assert len(alerts) == 1 and "already closed" in alerts[0].summary
