"""An order the 8-second wait gives up on may still be live at Alpaca. The
mirror must cancel it, read the final state, and book a fill that landed
during the cancel; when it cannot establish the final state it must say so
rather than report a plain 'unfilled' that a retry would trade twice."""

import httpx
import pytest

from midas.config import settings
from midas.execution import paper_broker as pb
from midas.models import (
    Direction,
    Instrument,
    Order,
    OrderReason,
    OrderSide,
    OrderStatus,
    PipelineRun,
    ResearchArtifact,
    RunKind,
    ThesisStatus,
    TradeThesis,
)


class FakeAlpaca:
    """The Alpaca order endpoints: one order whose state is scripted. `gets`
    is the sequence of GET bodies (the last repeats); `after_delete` replaces
    the state once a DELETE has been received."""

    def __init__(self, gets, *, after_delete=None, delete_status=204, delete_raises=False):
        self.gets = list(gets)
        self.after_delete = after_delete
        self.delete_status = delete_status
        self.delete_raises = delete_raises
        self.deleted = False
        self.calls: list[tuple[str, str]] = []

    def install(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        monkeypatch.setattr(httpx, "post", self.post)
        monkeypatch.setattr(httpx, "get", self.get)
        monkeypatch.setattr(httpx, "delete", self.delete)

    @staticmethod
    def _resp(url, status, body):
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    def post(self, url, *, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url))
        return self._resp(url, 200, {"id": "alp-1"})

    def get(self, url, *, headers=None, timeout=None):
        self.calls.append(("GET", url))
        if self.deleted and self.after_delete is not None:
            return self._resp(url, 200, self.after_delete)
        body = self.gets.pop(0) if len(self.gets) > 1 else self.gets[0]
        return self._resp(url, 200, body)

    def delete(self, url, *, headers=None, timeout=None):
        self.calls.append(("DELETE", url))
        if self.delete_raises:
            raise httpx.ConnectError("down")
        self.deleted = True
        return self._resp(url, self.delete_status, {})

    def verbs(self):
        return [v for v, _ in self.calls]


def _order(db):
    run = PipelineRun(kind=RunKind.committee, ticker="SPY")
    db.add(run)
    db.flush()
    art = ResearchArtifact(
        run_id=run.id, ticker="SPY", agent_slug="x", artifact_type="verdict", content={}
    )
    db.add(art)
    db.flush()
    thesis = TradeThesis(
        run_id=run.id,
        verdict_artifact_id=art.id,
        ticker="SPY",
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
        side=OrderSide.buy,
        instrument=Instrument.shares,
        symbol="SPY",
        qty=10,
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


NEW = {"status": "new", "filled_qty": "0"}
FILLED = {"status": "filled", "filled_qty": "10", "filled_avg_price": "100.5"}


def test_unfilled_order_is_cancelled_and_confirmed_dead(db, monkeypatch):
    fake = FakeAlpaca([NEW], after_delete={"status": "canceled", "filled_qty": "0"})
    fake.install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) is None
    assert "DELETE" in fake.verbs()


def test_a_fill_that_lands_during_the_cancel_is_a_fill(db, monkeypatch):
    # the order fills between the last poll and the DELETE, which Alpaca
    # refuses with 422; the ledger must book the fill, not 'unfilled'
    fake = FakeAlpaca([NEW], after_delete=FILLED, delete_status=422)
    fake.install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.5, "alp-1", 10.0)


def test_a_partial_fill_before_the_cancel_is_booked_at_the_filled_quantity(db, monkeypatch):
    partial = {"status": "canceled", "filled_qty": "4", "filled_avg_price": "100.25"}
    fake = FakeAlpaca([NEW], after_delete=partial)
    fake.install(monkeypatch)
    assert pb._mirror_to_alpaca(_order(db)) == (100.25, "alp-1", 4.0)


def test_a_failed_cancel_with_the_order_still_live_is_unresolved(db, monkeypatch):
    fake = FakeAlpaca([NEW], delete_raises=True)
    fake.install(monkeypatch)
    with pytest.raises(pb.BrokerOrderUnresolved):
        pb._mirror_to_alpaca(_order(db))


def test_an_error_while_polling_still_cancels_the_order(db, monkeypatch):
    fake = FakeAlpaca([NEW], after_delete={"status": "canceled", "filled_qty": "0"})
    real_get = fake.get
    state = {"n": 0}

    def flaky_get(url, *, headers=None, timeout=None):
        state["n"] += 1
        if state["n"] == 2 and not fake.deleted:
            raise httpx.ReadTimeout("slow")
        return real_get(url, headers=headers, timeout=timeout)

    fake.install(monkeypatch)
    monkeypatch.setattr(httpx, "get", flaky_get)
    assert pb._mirror_to_alpaca(_order(db)) is None
    assert "DELETE" in fake.verbs()


def test_unresolved_order_is_rejected_for_good_with_an_alert(db, monkeypatch):
    from sqlalchemy import select

    from midas.models import AuditEvent

    def unresolved(order):
        raise pb.BrokerOrderUnresolved("alp-1: cancel unconfirmed")

    monkeypatch.setattr(pb, "mark_price", lambda db, o: 100.0)
    monkeypatch.setattr(pb, "_mirror_to_alpaca", unresolved)
    order = _order(db)
    pb.submit(db, order)
    assert order.status == OrderStatus.rejected
    assert not pb.is_transient_rejection(order)  # a retry could trade twice
    alerts = db.scalars(select(AuditEvent).where(AuditEvent.event_type == "ops.alert")).all()
    assert alerts and "alp-1" in alerts[0].summary


def test_a_broker_outage_is_a_transient_rejection(db, monkeypatch):
    monkeypatch.setattr(pb, "mark_price", lambda db, o: 100.0)
    monkeypatch.setattr(pb, "_mirror_to_alpaca", lambda o: None)
    monkeypatch.setattr(settings, "require_broker_fills", True)
    order = _order(db)
    pb.submit(db, order)
    assert order.status == OrderStatus.rejected
    assert pb.is_transient_rejection(order)


def test_cash_and_limit_rejections_are_terminal(db, monkeypatch):
    monkeypatch.setattr(pb, "mark_price", lambda db, o: 1_000_000.0)
    order = _order(db)
    pb.submit(db, order)
    assert order.status == OrderStatus.rejected and "insufficient" in order.error
    assert not pb.is_transient_rejection(order)
