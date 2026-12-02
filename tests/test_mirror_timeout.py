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


def test_a_gateway_error_with_no_such_order_is_transient(db, monkeypatch):
    fake = FakeAlpaca(post=(502, "bad gateway")).install(monkeypatch)
    order = _order(db)
    pb.submit(db, order)
    assert fake.verbs().count("LOOKUP") == pb.LOOKUP_TRIES
    assert pb.is_transient_rejection(order)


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


# ---------- time bound ----------


def test_six_orders_in_the_worst_case_stay_well_inside_the_pass_lock():
    from midas.scheduler.monitor import PASS_LOCK_TTL_MINUTES

    assert pb.WORST_CASE_ORDER_WAIT_S == 94  # the figure the comment in paper_broker states
    assert 6 * pb.WORST_CASE_ORDER_WAIT_S < 0.5 * PASS_LOCK_TTL_MINUTES * 60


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


def _unresolved(db, monkeypatch, **kwargs):
    """Leave an order unresolved: it timed out and the cancel never took."""
    fake = FakeAlpaca([NEW], delete_raises=True, **kwargs).install(monkeypatch)
    order = _order(db)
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
