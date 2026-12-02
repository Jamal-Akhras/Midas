"""The ledger records the regulatory fees the broker charges (FEE activities):
deducted from cash once each, keyed on the broker's activity id."""

import uuid
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from midas.config import settings
from midas.execution import income, paper_broker
from midas.models import (
    AuditEvent,
    Broker,
    Instrument,
    Order,
    OrderReason,
    OrderSide,
    OrderStatus,
)

TODAY = date(2026, 12, 2)


@pytest.fixture(autouse=True)
def broker_on(monkeypatch):
    monkeypatch.setattr(settings, "alpaca_mirror_orders", True)
    monkeypatch.setattr(settings, "alpaca_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_api_secret", "s")
    import httpx

    def offline(url, *args, **kwargs):  # market data and the calendar: unreachable
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [])
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [])
    monkeypatch.setattr(income, "fetch_distributions", lambda symbols, start, end: [])


def fill(db, symbol, side, qty, day, price=100.0):
    o = Order(
        thesis_id=uuid.uuid4(),
        side=side,
        instrument=Instrument.shares,
        symbol=symbol,
        qty=qty,
        reason=OrderReason.entry,
        status=OrderStatus.filled,
        broker=Broker.alpaca_paper,
        filled_price=price,
        filled_at=datetime(day.year, day.month, day.day, 15, 0, tzinfo=timezone.utc),
    )
    db.add(o)
    db.flush()
    return o


def buy(db, symbol, qty, day):
    return fill(db, symbol, OrderSide.buy, qty, day)


def sell(db, symbol, qty, day):
    return fill(db, symbol, OrderSide.sell, qty, day)


def dist(symbol="SGOV", ex="2026-12-01", per_share=0.30, pay="2026-12-04"):
    return {
        "symbol": symbol,
        "ex_date": ex,
        "pay_date": pay,
        "per_share": per_share,
        "source": "alpaca",
    }


def fee(n, amount=-0.01, day="2026-11-12"):
    return {
        "id": f"{day.replace('-', '')}::{n}",
        "activity_type": "FEE",
        "date": day,
        "net_amount": str(amount),
        "status": "executed",
    }


def events(db, event_type):
    return list(db.scalars(select(AuditEvent).where(AuditEvent.event_type == event_type)))


def account(db):
    return paper_broker.get_account(db)


def start(db, cash=1000.0):
    paper_broker.set_account(db, cash=cash, equity=cash)


# ---------------------------------------------------------------- fees


def test_a_fee_is_deducted_once_however_many_passes_run(db, monkeypatch):
    start(db)
    buy(db, "ACME", 1, date(2026, 11, 10))
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [fee("a")])
    for _ in range(3):
        income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 999.99
    [event] = events(db, "cash.fee")
    assert event.payload["amount"] == -0.01
    assert event.payload["activity_id"] == "20261112::a"
    assert event.payload["date"] == "2026-11-12"


def test_backfill_brings_ledger_cash_to_the_brokers_figure(db, monkeypatch):
    start(db, cash=146.07)  # ledger 146.07, broker 145.92: fifteen cents of fees
    buy(db, "ACME", 1, date(2026, 11, 10))
    monkeypatch.setattr(
        income, "fetch_fee_activities", lambda: [fee(i, day="2026-11-12") for i in range(15)]
    )
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 145.92
    assert len(events(db, "cash.fee")) == 15


def test_fee_fetch_failure_is_logged_and_retried_next_pass(db, monkeypatch):
    start(db)
    buy(db, "ACME", 1, date(2026, 11, 10))

    def down():
        raise RuntimeError("503")

    monkeypatch.setattr(income, "fetch_fee_activities", down)
    income.sync_income(db, today=TODAY)  # must not raise
    assert account(db)["cash"] == 1000.0
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [fee("a")])
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 999.99


def test_fees_dated_before_the_ledgers_first_fill_are_not_ours(db, monkeypatch):
    start(db)
    buy(db, "ACME", 1, date(2026, 11, 10))
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [fee("old", day="2026-10-01")])
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 1000.0


def test_nothing_is_fetched_when_the_broker_is_off(db, monkeypatch):
    start(db)
    buy(db, "ACME", 1, date(2026, 11, 10))
    monkeypatch.setattr(settings, "alpaca_mirror_orders", False)

    def boom():
        raise AssertionError("fetched with the broker off")

    monkeypatch.setattr(income, "fetch_fee_activities", boom)
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 1000.0


def test_a_fee_that_is_not_executed_is_not_deducted(db, monkeypatch):
    start(db)
    buy(db, "ACME", 1, date(2026, 11, 10))
    pending = {**fee("p", day="2026-12-01"), "status": "pending_new"}
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [pending])
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 1000.0
