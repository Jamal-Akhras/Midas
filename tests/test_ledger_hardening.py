"""Hardening of the income ledger: a claim commits with its effect or not at
all, a database error cannot reach the pass's own session, the sync runs
after the stop layer and at most hourly, the broker DIV path adopts every
activity, and the HTTP parsers are exercised against recorded-shape
responses (shapes seen in probes, values invented)."""

import uuid
from datetime import date, datetime, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from midas.config import settings
from midas.execution import income, paper_broker
from midas.models import (
    AuditEvent,
    Broker,
    CashIncome,
    Instrument,
    Order,
    OrderReason,
    OrderSide,
    OrderStatus,
    SystemState,
)
from midas.scheduler import monitor

TODAY = date(2026, 12, 2)


@pytest.fixture(autouse=True)
def broker_on(monkeypatch):
    monkeypatch.setattr(settings, "alpaca_mirror_orders", True)
    monkeypatch.setattr(settings, "alpaca_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_api_secret", "s")
    monkeypatch.setattr(income, "fetch_fee_activities", lambda: [])
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [])
    monkeypatch.setattr(income, "fetch_distributions", lambda symbols, start, end: [])


def fill(
    db,
    symbol,
    side,
    qty,
    when,
    instrument=Instrument.shares,
    broker=Broker.alpaca_paper,
):
    o = Order(
        thesis_id=uuid.uuid4(),
        side=side,
        instrument=instrument,
        symbol=symbol,
        qty=qty,
        reason=OrderReason.entry,
        status=OrderStatus.filled,
        broker=broker,
        filled_price=100.0,
        filled_at=when,
    )
    db.add(o)
    db.flush()
    return o


def utc(y, m, d, hh=15, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


def dist(symbol="SGOV", ex="2026-12-01", per_share=0.30, pay="2026-12-04", **extra):
    return {
        "symbol": symbol,
        "ex_date": ex,
        "pay_date": pay,
        "per_share": per_share,
        "source": "alpaca",
        **extra,
    }


def div(n, symbol="SGOV", day="2026-12-04", amount="14.99"):
    return {
        "id": f"{day.replace('-', '')}000000000::{n}",
        "activity_type": "DIV",
        "symbol": symbol,
        "date": day,
        "net_amount": amount,
        "status": "executed",
    }


def events(db, event_type):
    return list(db.scalars(select(AuditEvent).where(AuditEvent.event_type == event_type)))


def account(db):
    return paper_broker.get_account(db)


def start(db, cash=1000.0):
    paper_broker.set_account(db, cash=cash, equity=cash)


def rows(db, kind=None):
    q = select(CashIncome)
    if kind:
        q = q.where(CashIncome.kind == kind)
    return list(db.scalars(q))


# ------------------------------------------------ item 1: one transaction


def test_a_rolled_back_pass_leaves_no_claim_and_no_cash_change(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    db.commit()
    monkeypatch.setattr(
        income,
        "fetch_fee_activities",
        lambda: [{"id": "a", "date": "2026-12-01", "net_amount": "-0.01", "status": "executed"}],
    )
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert rows(db)  # claimed in this transaction
    db.rollback()  # the pass dies before its commit
    assert rows(db) == []
    assert account(db)["cash"] == 1000.0
    assert account(db)["distributions_usd"] == 0.0
    assert events(db, "cash.fee") == [] and events(db, "cash.distribution") == []


def test_dying_between_the_claim_and_the_effect_leaves_nothing(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    db.commit()
    monkeypatch.setattr(
        income,
        "fetch_fee_activities",
        lambda: [{"id": "a", "date": "2026-12-01", "net_amount": "-0.01", "status": "executed"}],
    )

    real_add_cash = income._add_cash

    def killed(db, amount):
        raise KeyboardInterrupt("killed after the claim")

    monkeypatch.setattr(income, "_add_cash", killed)
    with pytest.raises(KeyboardInterrupt):
        income.sync_income(db, today=TODAY)
    db.rollback()  # what closing the dead pass's session does
    assert rows(db) == []
    assert account(db)["cash"] == 1000.0
    monkeypatch.setattr(income, "_add_cash", real_add_cash)
    income.sync_income(db, today=TODAY)  # the next pass still applies it
    assert account(db)["cash"] == 999.99


# ------------------------------------------ item 2: its own session


def test_a_database_error_in_the_sync_never_reaches_the_callers_session(factory, monkeypatch):
    with factory() as db:
        start(db)
        fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
        db.commit()
    monkeypatch.setattr(
        income,
        "fetch_fee_activities",
        lambda: [{"id": "a", "date": "2026-12-01", "net_amount": "-0.01", "status": "executed"}],
    )
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])

    def locked(*a, **k):
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    monkeypatch.setattr(income, "record_event", locked)
    with factory() as caller:
        caller.execute(select(SystemState)).all()  # the pass's session is mid-flight
        out = income.run_income_sync(factory, today=TODAY)  # must not raise
        assert all("error" in v for v in out.values())
        assert account(caller)["cash"] == 1000.0  # the caller's session still works
        paper_broker.refresh_equity(caller)
        caller.commit()
    with factory() as db:
        assert rows(db) == []
        assert account(db)["cash"] == 1000.0
        assert db.get(SystemState, income.THROTTLE_KEY) is None  # failures retry next pass


def test_the_sync_commits_on_success_and_runs_at_most_hourly(factory, monkeypatch):
    with factory() as db:
        start(db)
        fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
        db.commit()
    calls = []

    def fees():
        calls.append("fees")
        return [{"id": "a", "date": "2026-12-01", "net_amount": "-0.01", "status": "executed"}]

    monkeypatch.setattr(income, "fetch_fee_activities", fees)
    income.run_income_sync(factory, today=TODAY)
    assert income.run_income_sync(factory, today=TODAY) == {"skipped": "throttled"}
    assert calls == ["fees"]
    with factory() as db:
        assert account(db)["cash"] == 999.99  # committed by the sync itself
        row = db.get(SystemState, income.THROTTLE_KEY)
        row.value = {"at": "2026-01-01T00:00:00+00:00"}  # an hour has long passed
        db.commit()
    income.run_income_sync(factory, today=TODAY)
    assert calls == ["fees", "fees"]


# ---------------------------------- item 3: after the stop layer, in the pass


def test_the_pass_runs_income_after_the_stop_layer_and_survives_its_failure(
    factory, demo_router, monkeypatch
):
    order = []
    with factory() as db:
        start(db)
        db.commit()
    monkeypatch.setattr(paper_broker, "fetch_alpaca_account", lambda: None)
    real_sync = paper_broker.sync_standing_stops

    def standing(db):
        order.append("stops")
        return real_sync(db)

    monkeypatch.setattr(paper_broker, "sync_standing_stops", standing)

    def boom(session_factory, **kw):
        order.append("income")
        raise RuntimeError("income exploded")

    monkeypatch.setattr(income, "run_income_sync", boom)
    monitor.run_monitor_once(factory, demo_router)  # the pass completes anyway
    assert order == ["stops", "income"]


def test_the_pass_credits_a_fee_through_the_monitor(factory, demo_router, monkeypatch):
    with factory() as db:
        start(db)
        fill(db, "ACME", OrderSide.buy, 1, utc(2026, 11, 10), broker=Broker.paper_sim)
        db.commit()
    monkeypatch.setattr(paper_broker, "fetch_alpaca_account", lambda: None)
    monkeypatch.setattr(
        income,
        "fetch_fee_activities",
        lambda: [{"id": "a", "date": "2026-12-01", "net_amount": "-0.01", "status": "executed"}],
    )
    monitor.run_monitor_once(factory, demo_router)
    with factory() as db:
        assert account(db)["cash"] == 999.99


def test_loss_limit_anchors_and_the_broker_check_read_tradable_equity(
    factory, demo_router, monkeypatch
):
    with factory() as db:
        start(db, cash=1000.0)
        income.add_to_bucket(db, 100.0)
        db.commit()
    monkeypatch.setattr(
        paper_broker, "fetch_alpaca_account", lambda: {"equity": 1000.0, "cash": 1000.0}
    )
    monitor.run_monitor_once(factory, demo_router)
    with factory() as db:
        anchors = db.get(SystemState, "equity_anchors").value
        assert anchors["last_equity"] == 1000.0 and anchors["day_equity"] == 1000.0
        assert events(db, "ops.alert") == []


def test_the_ui_state_carries_total_equity(factory, monkeypatch):
    from midas.ui import server

    with factory() as db:
        paper_broker.set_account(db, cash=1000.0, equity=900.0)  # a stale stored figure
        income.add_to_bucket(db, 15.0)
        db.commit()
    monkeypatch.setattr(server, "session_factory", factory)
    account_view = server.build_state()["account"]
    assert account_view["equity"] == 1000.0
    assert account_view["distributions_usd"] == 15.0
    assert account_view["total_equity"] == 1015.0


# ------------------------------------ item 4: ask past today for the feed


def test_the_distribution_feed_is_asked_for_future_dated_rows(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    seen = {}

    def fake(symbols, a, b):
        seen["args"] = (symbols, a, b)
        return []

    monkeypatch.setattr(income, "fetch_distributions", fake)
    income.sync_income(db, today=TODAY)
    assert seen["args"] == (["SGOV"], date(2026, 11, 20), date(2027, 1, 31))


def test_a_future_ex_date_in_the_feed_is_not_credited_early(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist(ex="2027-01-02")])
    income.sync_income(db, today=TODAY)
    assert rows(db, "distribution") == []


# ----------------------------------------- item 5: every DIV is adopted


def test_an_unmatched_div_is_adopted_into_cash_once_and_logged(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [div(1, day="2026-11-25")])
    for _ in range(2):
        income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 1014.99
    [event] = events(db, "cash.distribution_broker_credited")
    assert event.payload["matched"] is False


def test_two_divs_for_one_symbol_are_both_adopted(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(
        income,
        "fetch_div_activities",
        lambda: [div(1, day="2026-11-25", amount="10.00"), div(2, day="2026-11-26", amount="5.00")],
    )
    income.sync_income(db, today=TODAY)
    assert account(db)["cash"] == 1015.0


def test_a_div_months_before_the_ex_date_does_not_stand_in_for_it(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [div(1, day="2026-06-04")])
    income.sync_income(db, today=TODAY)
    acct = account(db)
    assert acct["distributions_usd"] == 15.0  # still credited to the bucket
    assert acct["cash"] == 1014.99  # and the old DIV is adopted on its own


def test_a_div_paid_weeks_after_the_ex_date_matches_its_pay_date(db, monkeypatch):
    start(db)
    fill(db, "SPY", OrderSide.buy, 10, utc(2026, 11, 20))
    spy = dist(symbol="SPY", ex="2026-12-01", per_share=1.9, pay="2027-01-12")
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [spy])
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 19.0
    monkeypatch.setattr(
        income, "fetch_div_activities", lambda: [div(1, "SPY", "2027-01-12", "18.95")]
    )
    income.sync_income(db, today=date(2027, 1, 12))
    income.sync_income(db, today=date(2027, 1, 12))
    acct = account(db)
    assert acct["distributions_usd"] == 0.0
    assert acct["cash"] == 1018.95
    [event] = events(db, "cash.distribution_broker_credited")
    assert event.payload["reclassified_from_bucket"] == 19.0


def test_a_div_on_another_date_falls_back_to_the_nearest_earlier_ex_date(db, monkeypatch):
    start(db)
    fill(db, "SPY", OrderSide.buy, 10, utc(2026, 11, 20))
    spy = dist(symbol="SPY", ex="2026-12-01", per_share=1.9, pay="2027-01-12")
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [spy])
    income.sync_income(db, today=TODAY)
    monkeypatch.setattr(
        income, "fetch_div_activities", lambda: [div(1, "SPY", "2027-01-14", "18.95")]
    )
    income.sync_income(db, today=date(2027, 1, 14))
    assert account(db)["distributions_usd"] == 0.0
    assert account(db)["cash"] == 1018.95


def test_a_div_adopted_before_its_distribution_is_known_is_not_counted_twice(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_div_activities", lambda: [div(1, day="2026-12-04")])
    income.sync_income(db, today=date(2026, 12, 4))  # the feed has not published the row
    assert account(db)["cash"] == 1014.99
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=date(2026, 12, 4))
    acct = account(db)
    assert acct["distributions_usd"] == 0.0
    assert acct["cash"] == 1014.99


# ---------------------------------------------- item 6: at the open


def test_the_ex_date_credit_waits_for_the_session_to_open(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    monkeypatch.setattr(monitor, "_minutes_since_open", lambda: -30.0)
    income.sync_income(db, today=date(2026, 12, 1))
    assert account(db)["distributions_usd"] == 0.0
    monkeypatch.setattr(monitor, "_minutes_since_open", lambda: 2.0)
    income.sync_income(db, today=date(2026, 12, 1))
    assert account(db)["distributions_usd"] == 15.0


def test_an_earlier_ex_date_is_credited_whatever_the_time_of_day(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    monkeypatch.setattr(monitor, "_minutes_since_open", lambda: -300.0)
    income.sync_income(db, today=date(2026, 12, 2))
    assert account(db)["distributions_usd"] == 15.0


# ------------------------------------------- item 7: no noise, no claims


def test_a_symbol_not_held_and_not_traded_around_the_ex_date_leaves_no_trace(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 10))
    fill(db, "SGOV", OrderSide.sell, 50, utc(2026, 11, 25))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert rows(db, "distribution") == []
    assert events(db, "cash.distribution_skipped") == []


def test_an_ex_date_before_the_first_fill_leaves_no_trace(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    monkeypatch.setattr(
        income, "fetch_distributions", lambda s, a, b: [dist(ex="2026-11-02", pay="2026-11-05")]
    )
    income.sync_income(db, today=TODAY)
    assert rows(db, "distribution") == []
    assert events(db, "cash.distribution_skipped") == []
    assert events(db, "cash.distribution") == []


def test_the_skip_event_is_written_once_for_a_buy_on_the_ex_date(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 12, 1, 14, 35))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    for _ in range(3):
        income.sync_income(db, today=TODAY)
    assert len(events(db, "cash.distribution_skipped")) == 1


# ---------------------------------- item 8: two on one ex-date


def test_a_regular_and_a_special_on_one_ex_date_with_ids_are_both_credited(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    regular = dist(per_share=0.30, id="ca-1")
    special = dist(per_share=0.50, id="ca-2")
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [regular, special])
    for _ in range(2):
        income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 40.0
    assert len(events(db, "cash.distribution")) == 2


def test_same_day_amounts_without_ids_are_summed_into_one_credit(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    two = [dist(per_share=0.30), dist(per_share=0.50)]
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: two)
    for _ in range(2):
        income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 40.0
    assert len(events(db, "cash.distribution")) == 1


# ------------------------------------- item 10: the mutations that survived


def test_quantity_held_uses_new_york_dates_not_utc(db, monkeypatch):
    start(db)
    # 02:00 UTC on 2 Dec is 21:00 ET on 1 Dec: held at the close before a 2 Dec ex-date
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 12, 2, 2, 0))
    monkeypatch.setattr(
        income, "fetch_distributions", lambda s, a, b: [dist(ex="2026-12-02", pay="2026-12-05")]
    )
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 15.0


def test_a_late_session_buy_on_the_ex_date_in_utc_next_day_does_not_earn_it(db, monkeypatch):
    start(db)
    # 23:30 UTC on 1 Dec is 18:30 ET on 1 Dec: bought on the ex-date
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 12, 1, 23, 30))
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 0.0


def test_option_fills_are_not_shares_held(db, monkeypatch):
    start(db)
    fill(db, "SGOV", OrderSide.buy, 50, utc(2026, 11, 20))
    fill(db, "SGOV", OrderSide.buy, 100, utc(2026, 11, 21), instrument=Instrument.option)
    monkeypatch.setattr(income, "fetch_distributions", lambda s, a, b: [dist()])
    income.sync_income(db, today=TODAY)
    assert account(db)["distributions_usd"] == 15.0


# ------------------------------------------------- the HTTP parsers


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


def test_activities_are_paged_in_ascending_order_with_a_timeout(monkeypatch):
    first = [{"id": f"id{i:03d}", "activity_type": "FEE"} for i in range(100)]
    second = [{"id": "id100", "activity_type": "FEE"}]
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params), timeout))
        return FakeResponse(second if params.get("page_token") else first)

    monkeypatch.setattr(httpx, "get", fake_get)
    got = income._fetch_activities("FEE")
    assert [a["id"] for a in got][-1] == "id100" and len(got) == 101
    assert calls[0][0].endswith("/v2/account/activities")
    assert calls[0][1]["activity_types"] == "FEE" and calls[0][1]["direction"] == "asc"
    assert calls[1][1]["page_token"] == "id099"
    assert all(c[2] for c in calls)  # an explicit timeout on every call


def test_the_alpaca_corporate_actions_parser_pages_and_keeps_the_action_id(monkeypatch):
    page1 = {
        "corporate_actions": {
            "cash_dividends": [
                {
                    "id": "aaa",
                    "symbol": "sgov",
                    "ex_date": "2026-12-01",
                    "payable_date": "2026-12-04",
                    "rate": 0.31,
                    "special": False,
                }
            ]
        },
        "next_page_token": "tok",
    }
    page2 = {
        "corporate_actions": {
            "cash_dividends": [{"id": "bbb", "symbol": "SPY", "ex_date": "2026-12-18", "rate": 1.9}]
        },
        "next_page_token": None,
    }
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params), timeout))
        return FakeResponse(page2 if params.get("page_token") else page1)

    monkeypatch.setattr(httpx, "get", fake_get)
    got = income._fetch_alpaca_distributions(["SGOV", "SPY"], date(2026, 11, 1), date(2027, 1, 31))
    assert got == [
        {
            "symbol": "SGOV",
            "ex_date": "2026-12-01",
            "pay_date": "2026-12-04",
            "per_share": 0.31,
            "source": "alpaca",
            "id": "aaa",
        },
        {
            "symbol": "SPY",
            "ex_date": "2026-12-18",
            "pay_date": None,
            "per_share": 1.9,
            "source": "alpaca",
            "id": "bbb",
        },
    ]
    assert calls[0][0].endswith("/v1/corporate-actions")
    assert calls[0][1]["symbols"] == "SGOV,SPY" and calls[0][1]["types"] == "cash_dividend"
    assert calls[0][1]["end"] == "2027-01-31"
    assert calls[1][1]["page_token"] == "tok"
    assert all(c[2] for c in calls)


def test_the_yfinance_parser_keeps_only_positive_in_range_dividends_with_a_timeout(monkeypatch):
    import pandas as pd

    seen = []

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            seen.append(kwargs)
            idx = pd.DatetimeIndex(
                ["2026-10-30", "2026-12-01", "2026-12-02"], tz="America/New_York"
            )
            return pd.DataFrame({"Dividends": [0.4, 0.31, 0.0]}, index=idx)

    class FakeYF:
        Ticker = FakeTicker

    monkeypatch.setattr("midas.tools.market_data._yf", lambda: FakeYF)
    got = income._fetch_yfinance_distributions(["SGOV"], date(2026, 11, 1), date(2027, 1, 31))
    assert got == [
        {
            "symbol": "SGOV",
            "ex_date": "2026-12-01",
            "pay_date": None,
            "per_share": 0.31,
            "source": "yfinance",
        }
    ]
    assert seen[0]["timeout"]


# --------------------------------------------------------- labels


def test_the_brief_shows_income_beside_tradable_equity(db):
    from midas.models import utcnow
    from midas.notify.brief import build_brief, format_brief

    start(db, cash=1000.0)
    income.add_to_bucket(db, 15.0)
    brief = build_brief(db, now=utcnow())
    assert brief.income == 15.0
    assert "income $15.00" in format_brief(brief)
