"""The ledger records what the broker charges (regulatory fees) and credits
what the broker never pays (distributions, which Alpaca paper does not
simulate). Distributions go to a separate bucket, not to spendable cash:
tradable equity (cash + positions) sizes every order, total equity
(tradable + distributions) is what the recorded curve reports."""

import uuid
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from midas.config import settings
from midas.execution import income, paper_broker
from midas.models import (
    AuditEvent,
    Broker,
    CashIncome,
    EquityPoint,
    Instrument,
    Order,
    OrderReason,
    OrderSide,
    OrderStatus,
)
from midas.models.history import record_equity_point

TODAY = date(2026, 12, 2)
_REAL_FETCH_DISTRIBUTIONS = income.fetch_distributions  # before the autouse stub


@pytest.fixture(autouse=True)
def broker_on(monkeypatch):
    monkeypatch.setattr(settings, "alpaca_mirror_orders", True)
    monkeypatch.setattr(settings, "alpaca_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_api_secret", "s")
    import httpx

    def offline(url, *args, **kwargs):  # market data and the calendar: unreachable
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    monkeypatch.setattr(
        settings, "core_enabled", False
    )  # these tests are about income, not the core book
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


# ------------------------------------------------------- distributions


def test_held_through_the_ex_date_is_credited_to_the_bucket_not_to_cash(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    acct = account(db)
    assert acct["distributions_usd"] == 15.0  # 0.30 x 50
    assert acct["cash"] == 1000.0  # never spendable
    [event] = events(db, "cash.distribution")
    p = event.payload
    assert (p["symbol"], p["ex_date"], p["pay_date"]) == ("SGOV", "2026-12-01", "2026-12-04")
    assert (p["per_share"], p["qty"], p["amount"], p["source"]) == (0.30, 50, 15.0, "alpaca")


def test_bought_on_the_ex_date_does_not_earn_it(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 12, 1))  # the monthly rebalance buys on the ex-date
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert account(db).get("distributions_usd", 0.0) == 0.0
    assert events(db, "cash.distribution") == []
    [skipped] = events(db, "cash.distribution_skipped")
    assert skipped.payload["reason"] == "nothing held"


def test_sold_on_the_ex_date_still_earns_it(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    sell(db, "SGOV", 50, date(2026, 12, 1))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 15.0


def test_quantity_is_buys_minus_sells_before_the_ex_date(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 10))
    sell(db, "SGOV", 20, date(2026, 11, 25))
    buy(db, "SGOV", 100, date(2026, 12, 1))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 9.0  # 0.30 x 30


def test_a_future_ex_date_waits(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist(ex="2026-12-03")])
    income.sync_income(db, today=TODAY)
    assert account(db).get("distributions_usd", 0.0) == 0.0
    income.sync_income(db, today=date(2026, 12, 3))
    assert account(db)["distributions_usd"] == 15.0


def test_running_twice_credits_once(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 15.0
    assert len(events(db, "cash.distribution")) == 1


def test_the_database_refuses_a_second_credit_for_the_same_symbol_and_ex_date(db):
    db.add(CashIncome(kind="distribution", key="SGOV:2026-12-01", symbol="SGOV", amount=15.0))
    db.flush()
    db.add(CashIncome(kind="distribution", key="SGOV:2026-12-01", symbol="SGOV", amount=15.0))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_a_broker_div_activity_prevents_the_bucket_credit_and_moves_cash(db, monkeypatch):
    start(db, cash=1000.0)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    div = {
        "id": "20261204000000000::div1",
        "activity_type": "DIV",
        "symbol": "SGOV",
        "date": "2026-12-04",
        "net_amount": "14.99",
    }
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [div])
    income.sync_income(db, today=TODAY)
    acct = account(db)
    assert acct.get("distributions_usd", 0.0) == 0.0
    assert acct["cash"] == 1014.99  # the broker's amount, so the two cash figures stay equal
    assert events(db, "cash.distribution") == []
    [event] = events(db, "cash.distribution_broker_credited")
    assert event.payload["amount"] == 14.99
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 1014.99


def test_a_div_activity_arriving_after_the_bucket_credit_is_reclassified(db, monkeypatch):
    start(db, cash=1000.0)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 15.0
    div = {
        "id": "20261204000000000::div1",
        "activity_type": "DIV",
        "symbol": "SGOV",
        "date": "2026-12-04",
        "net_amount": "14.99",
    }
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [div])
    income.sync_income(db, today=TODAY)
    income.sync_income(db, today=TODAY)
    acct = account(db)
    assert acct["distributions_usd"] == 0.0
    assert acct["cash"] == 1014.99
    assert len(events(db, "cash.distribution_broker_credited")) == 1


def test_a_down_data_source_neither_crashes_nor_loses_the_credit(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))

    def down(symbols, a, b):
        raise income.DistributionSourceError("both sources down")

    monkeypatch.setattr(income, "fetch_distributions", down)
    income.sync_income(db, today=TODAY)  # must not raise
    assert account(db).get("distributions_usd", 0.0) == 0.0
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=date(2026, 12, 9))  # first seen a week late
    assert account(db)["distributions_usd"] == 15.0
    [event] = events(db, "cash.distribution")
    assert event.payload["ex_date"] == "2026-12-01"  # dated to its ex-date


def test_an_unexpected_error_in_a_stage_does_not_break_the_pass(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))

    def boom(symbols, a, b):
        raise ValueError("malformed")

    monkeypatch.setattr(income, "fetch_distributions", boom)
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [fee("a", day="2026-12-01")])
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 999.99  # the fee stage still ran


def test_the_broker_data_api_is_asked_first_and_yfinance_only_as_fallback(monkeypatch):
    calls = []

    def alpaca(symbols, start_, end):
        calls.append("alpaca")
        raise RuntimeError("401")

    def yf(symbols, start_, end):
        calls.append("yfinance")
        return [dist()]

    monkeypatch.setattr(income, "_fetch_alpaca_distributions", alpaca)
    monkeypatch.setattr(income, "_fetch_yfinance_distributions", yf)
    assert _REAL_FETCH_DISTRIBUTIONS(["SGOV"], date(2026, 11, 1), TODAY) == [dist()]
    assert calls == ["alpaca", "yfinance"]


# -------------------------------------------------------------- equity


def test_a_credit_leaves_tradable_equity_alone_and_lifts_total(db, monkeypatch):
    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    before = paper_broker.refresh_equity(db)
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert paper_broker.refresh_equity(db) == before
    acct = account(db)
    assert acct["equity"] == before
    assert acct["distributions_usd"] == 15.0
    assert acct["total_equity"] == round(before + 15.0, 2)


def test_other_account_writes_keep_the_bucket(db):
    start(db)
    income.add_to_bucket(db, 15.0)
    paper_broker.set_account(db, cash=900.0, equity=900.0)
    assert account(db)["distributions_usd"] == 15.0


def test_the_recorded_equity_point_is_total_equity(db):
    start(db)
    income.add_to_bucket(db, 15.0)
    paper_broker.refresh_equity(db)
    point = record_equity_point(db)
    assert point.equity == 1015.0
    assert point.cash == 1000.0
    assert db.scalars(select(EquityPoint)).one().equity == 1015.0


def test_the_divergence_check_compares_the_broker_with_tradable_equity(
    factory, demo_router, monkeypatch
):
    from midas.scheduler import monitor

    with factory() as db:
        start(db, cash=1000.0)
        income.add_to_bucket(db, 100.0)  # 10% of the account, would trip the 3% alert
        db.commit()
    monkeypatch.setattr(
        paper_broker, "fetch_alpaca_account", lambda: {"equity": 1000.0, "cash": 1000.0}
    )
    monitor.run_monitor_once(factory, demo_router)
    with factory() as db:
        assert events(db, "ops.alert") == []
        row = db.get(paper_broker.SystemState, "broker_equity")
        assert row.value["internal"] == 1000.0


def test_core_sizing_sees_tradable_equity(db, monkeypatch):
    from midas.strategy import core

    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "core_enabled", True)
    monkeypatch.setattr(settings, "core_universe", "ACME,BOLT,DUNE")
    monkeypatch.setattr(settings, "core_allocation_pct", 60.0)
    monkeypatch.setattr(settings, "core_trend_window", 20)
    start(db, cash=10_000.0)
    before = core.build_plan(db).equity
    income.add_to_bucket(db, 500.0)
    assert core.build_plan(db).equity == before == 10_000.0


def test_stats_report_cumulative_fees_and_distributions(db, monkeypatch):
    from midas.outcomes.scoring import stats

    start(db)
    buy(db, "SGOV", 50, date(2026, 11, 20))
    monkeypatch.setattr(
        income,
        "fetch_fee_activities",
        lambda: [fee("a", day="2026-12-01"), fee("b", day="2026-12-01")],
    )
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert stats(db)["income"] == {"fees_usd": -0.02, "distributions_usd": 15.0}
