"""Cash the broker's books know about and Midas's ledger did not.

Two things, both kept out of the order path:

- Fees. Alpaca paper charges small regulatory fees (FEE activities, a cent
  at a time) that fills do not carry. Each one is deducted from ledger cash
  once, keyed on the broker's activity id, so ledger cash tracks the broker's.
- Distributions. Alpaca paper does not simulate dividends, so an ETF that
  pays its whole return as a distribution (SGOV) shows every ex-date as a
  loss. The ledger credits per-share amount x the quantity held at the close
  before the ex-date, on the ex-date. The money goes to a separate bucket
  (`distributions_usd` on the paper account), never to cash: the broker will
  never hold it, so spendable cash must not include it. Tradable equity (cash
  + positions) sizes orders; total equity (tradable + the bucket) is what the
  recorded equity curve reports.

Every credit is claimed first in `cash_income` (unique on kind + key), so a
repeated pass, a restart or a retry cannot apply one twice. If the broker
itself pushed a DIV activity for a distribution (Alpaca support can), its
cash is adopted into ledger cash and the bucket is not credited.

`sync_income` is called once per monitor pass and never raises."""

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from midas.audit import record_event
from midas.models import (
    ActorType,
    CashIncome,
    Instrument,
    Order,
    OrderSide,
    OrderStatus,
    SystemState,
    aware,
)

logger = logging.getLogger(__name__)

BUCKET_KEY = "distributions_usd"
_MAX_PAGES = 50
# a broker DIV activity is dated its pay date, which follows the ex-date by
# days; a source that gives no pay date is matched inside this window
_PAY_WINDOW_DAYS = 14


class DistributionSourceError(RuntimeError):
    """Neither the broker's data API nor yfinance could say."""


# ------------------------------------------------------------ the account


def with_total(value: dict) -> dict:
    """The account dict as callers see it: `equity` stays tradable equity
    (cash + marked positions); the bucket and the total are added."""
    out = dict(value)
    bucket = round(float(out.get(BUCKET_KEY) or 0.0), 2)
    out[BUCKET_KEY] = bucket
    out["total_equity"] = round(float(out.get("equity") or 0.0) + bucket, 2)
    return out


def add_to_bucket(db: Session, amount: float) -> None:
    from midas.execution.paper_broker import ACCOUNT_KEY, get_account

    get_account(db)  # creates the row on a fresh ledger
    row = db.get(SystemState, ACCOUNT_KEY)
    current = float((row.value or {}).get(BUCKET_KEY) or 0.0)
    row.value = {**row.value, BUCKET_KEY: round(current + amount, 2)}
    db.flush()


def _add_cash(db: Session, amount: float) -> None:
    from midas.execution.paper_broker import get_account, set_account

    account = get_account(db)
    set_account(db, cash=account["cash"] + amount, equity=account["equity"])


def totals(db: Session) -> dict:
    """Cumulative fees (negative) and distributions credited to the bucket."""
    rows = db.scalars(select(CashIncome)).all()
    fees = sum(r.amount for r in rows if r.kind == "fee")
    dists = sum(r.amount for r in rows if r.kind == "distribution" and r.destination == "bucket")
    return {"fees_usd": round(fees, 2), "distributions_usd": round(dists, 2)}


# ------------------------------------------------------------- broker I/O


def broker_enabled() -> bool:
    from midas.config import settings

    return bool(
        settings.alpaca_mirror_orders and settings.alpaca_api_key and settings.alpaca_api_secret
    )


def _fetch_activities(activity_type: str) -> list[dict]:
    import httpx

    from midas.config import settings
    from midas.execution.paper_broker import _alpaca_headers

    out: list[dict] = []
    token: str | None = None
    for _ in range(_MAX_PAGES):
        params: dict[str, Any] = {
            "activity_types": activity_type,
            "direction": "asc",
            "page_size": 100,
        }
        if token:
            params["page_token"] = token
        r = httpx.get(
            f"{settings.alpaca_paper_base_url}/v2/account/activities",
            params=params,
            headers=_alpaca_headers(),
            timeout=20,
        )
        r.raise_for_status()
        page = r.json()
        out.extend(page)
        if len(page) < 100:
            break
        token = page[-1]["id"]
    return out


def fetch_fee_activities() -> list[dict]:
    return _fetch_activities("FEE")


def fetch_div_activities() -> list[dict]:
    return _fetch_activities("DIV")


def _fetch_alpaca_distributions(symbols: list[str], start: date, end: date) -> list[dict]:
    import httpx

    from midas.config import settings
    from midas.execution.paper_broker import _alpaca_headers

    out: list[dict] = []
    token: str | None = None
    for _ in range(_MAX_PAGES):
        params: dict[str, Any] = {
            "symbols": ",".join(symbols),
            "types": "cash_dividend",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "limit": 1000,
        }
        if token:
            params["page_token"] = token
        r = httpx.get(
            f"{settings.alpaca_data_base_url}/v1/corporate-actions",
            params=params,
            headers=_alpaca_headers(),
            timeout=20,
        )
        r.raise_for_status()
        body = r.json()
        for row in (body.get("corporate_actions") or {}).get("cash_dividends") or []:
            out.append(
                {
                    "symbol": str(row["symbol"]).upper(),
                    "ex_date": str(row["ex_date"])[:10],
                    "pay_date": (str(row.get("payable_date") or "")[:10] or None),
                    "per_share": float(row["rate"]),
                    "source": "alpaca",
                }
            )
        token = body.get("next_page_token")
        if not token:
            break
    return out


def _fetch_yfinance_distributions(symbols: list[str], start: date, end: date) -> list[dict]:
    from midas.tools.market_data import _yf

    yf = _yf()
    if yf is None:
        raise RuntimeError("yfinance is not installed")
    out: list[dict] = []
    for symbol in symbols:
        series = yf.Ticker(symbol).dividends
        for stamp, amount in series.items():
            ex = stamp.date()
            if start <= ex <= end and float(amount) > 0:
                out.append(
                    {
                        "symbol": symbol,
                        "ex_date": ex.isoformat(),
                        "pay_date": None,
                        "per_share": float(amount),
                        "source": "yfinance",
                    }
                )
    return out


def fetch_distributions(symbols: list[str], start: date, end: date) -> list[dict]:
    """Cash distributions with ex-dates in [start, end]: the broker's data API
    first (the repo's convention), yfinance when it fails or has no key."""
    from midas.config import settings

    if settings.alpaca_api_key and settings.alpaca_api_secret:
        try:
            return _fetch_alpaca_distributions(symbols, start, end)
        except Exception as exc:
            logger.warning(
                "alpaca corporate actions failed (%s); trying yfinance", type(exc).__name__
            )
    try:
        return _fetch_yfinance_distributions(symbols, start, end)
    except Exception as exc:
        raise DistributionSourceError(f"no distribution source: {type(exc).__name__}") from exc


# ------------------------------------------------------------------ helpers


def today_et() -> date:
    from zoneinfo import ZoneInfo

    from midas.models import utcnow

    return utcnow().astimezone(ZoneInfo("America/New_York")).date()


def _et_date(ts: datetime) -> date:
    from zoneinfo import ZoneInfo

    return aware(ts).astimezone(ZoneInfo("America/New_York")).date()


def _claim(
    db: Session,
    *,
    kind: str,
    key: str,
    symbol: str = "",
    event_date: str = "",
    amount: float = 0.0,
    destination: str = "none",
) -> CashIncome | None:
    """Insert the unique row that licenses one application. None when the
    database already holds it (the caller does nothing)."""
    row = CashIncome(
        kind=kind,
        key=key,
        symbol=symbol,
        event_date=event_date,
        amount=amount,
        destination=destination,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        return None
    return row


def _claimed(db: Session, kind: str) -> set[str]:
    return set(db.scalars(select(CashIncome.key).where(CashIncome.kind == kind)))


def _filled_shares(db: Session) -> list[Order]:
    return [
        o
        for o in db.scalars(
            select(Order).where(
                Order.status == OrderStatus.filled, Order.instrument == Instrument.shares
            )
        )
        if o.filled_at is not None
    ]


def _parse(day: str) -> date | None:
    try:
        return date.fromisoformat(day[:10])
    except ValueError:
        return None


# --------------------------------------------------------------------- fees


def sync_fees(db: Session, today: date) -> dict:
    try:
        activities = fetch_fee_activities()
    except Exception as exc:
        logger.warning("broker fee fetch failed (%s); retrying next pass", type(exc).__name__)
        return {"error": type(exc).__name__}
    fills = [o for o in db.scalars(select(Order).where(Order.status == OrderStatus.filled))]
    firsts = [_et_date(o.filled_at) for o in fills if o.filled_at is not None]
    if not firsts:
        return {"deducted": 0}  # nothing has filled, so there is nothing to be charged for
    ledger_start = min(firsts)
    deducted = 0
    for act in sorted(activities, key=lambda a: (str(a.get("date")), str(a.get("id")))):
        activity_id = str(act.get("id") or "")
        day = _parse(str(act.get("date") or ""))
        if not activity_id or day is None or day < ledger_start:
            continue  # another account's history, or before this ledger began
        if str(act.get("status") or "executed").lower() != "executed":
            continue
        amount = round(float(act.get("net_amount") or 0.0), 2)
        if amount == 0.0:
            continue
        row = _claim(
            db,
            kind="fee",
            key=activity_id,
            event_date=day.isoformat(),
            amount=amount,
            destination="cash",
        )
        if row is None:
            continue
        _add_cash(db, amount)
        record_event(
            db,
            event_type="cash.fee",
            summary=f"broker fee {amount:+.2f} on {day.isoformat()} deducted from cash",
            actor_type=ActorType.system,
            payload={
                "amount": amount,
                "activity_id": activity_id,
                "date": day.isoformat(),
                "sub_type": act.get("activity_sub_type"),
            },
        )
        deducted += 1
    return {"deducted": deducted}


# ---------------------------------------------------------- distributions


def held_before(orders: list[Order], symbol: str, ex_date: date) -> float:
    """Shares held at the close of the trading day before the ex-date: buys
    minus sells filled before the ex-date (New York dates), not the current
    position."""
    qty = 0.0
    for o in orders:
        if o.symbol != symbol or _et_date(o.filled_at) >= ex_date:
            continue
        qty += o.qty if o.side == OrderSide.buy else -o.qty
    return round(qty, 6)


def _matching_div(
    divs: list[dict], symbol: str, ex: date, pay: date | None, adopted: set[str]
) -> dict | None:
    for d in divs:
        if str(d.get("symbol", "")).upper() != symbol or str(d.get("id")) in adopted:
            continue
        paid = _parse(str(d.get("date") or ""))
        if paid is None:
            continue
        if pay is not None and paid in (pay, ex):
            return d
        if pay is None and ex <= paid <= ex + timedelta(days=_PAY_WINDOW_DAYS):
            return d
    return None


def _broker_credit(db: Session, d: dict, symbol: str, ex: str, **extra: Any) -> float:
    amount = round(float(d.get("net_amount") or 0.0), 2)
    _add_cash(db, amount)
    payload = {
        "symbol": symbol,
        "ex_date": ex,
        "amount": amount,
        "activity_id": str(d.get("id")),
        "pay_date": str(d.get("date") or ""),
        **extra,
    }
    record_event(
        db,
        event_type="cash.distribution_broker_credited",
        summary=f"{symbol} {ex}: the broker paid {amount:.2f} into cash; ledger cash adopts it",
        actor_type=ActorType.system,
        payload=payload,
    )
    return amount


def sync_distributions(db: Session, today: date) -> dict:
    orders = _filled_shares(db)
    first_fill: dict[str, date] = {}
    for o in orders:
        day = _et_date(o.filled_at)
        if o.symbol not in first_fill or day < first_fill[o.symbol]:
            first_fill[o.symbol] = day
    if not first_fill:
        return {"credited": 0}
    try:
        known = fetch_distributions(sorted(first_fill), min(first_fill.values()), today)
        divs = fetch_div_activities()
    except Exception as exc:
        logger.warning(
            "distribution lookup failed (%s); the credit waits for a later pass",
            type(exc).__name__,
        )
        return {"error": type(exc).__name__}

    done = _claimed(db, "distribution")
    adopted = _claimed(db, "broker_div")
    credited = 0
    for d in sorted(known, key=lambda x: (x["ex_date"], x["symbol"])):
        symbol, ex_s = d["symbol"], d["ex_date"]
        ex = _parse(ex_s)
        key = f"{symbol}:{ex_s}"
        if ex is None or ex > today or key in done or symbol not in first_fill:
            continue
        if ex < first_fill[symbol]:
            continue  # before this ledger ever held it
        pay = _parse(d.get("pay_date") or "")
        qty = held_before(orders, symbol, ex)
        per_share = float(d["per_share"])
        base = {"symbol": symbol, "ex_date": ex_s, "pay_date": d.get("pay_date")}
        if qty <= 1e-9:
            if _claim(db, kind="distribution", key=key, symbol=symbol, event_date=ex_s) is None:
                continue
            record_event(
                db,
                event_type="cash.distribution_skipped",
                summary=f"{symbol} {ex_s}: not credited, nothing held before the ex-date",
                actor_type=ActorType.system,
                payload={**base, "reason": "nothing held", "per_share": per_share},
            )
            continue
        broker = _matching_div(divs, symbol, ex, pay, adopted)
        if broker is not None:
            amount = round(float(broker.get("net_amount") or 0.0), 2)
            row = _claim(
                db,
                kind="distribution",
                key=key,
                symbol=symbol,
                event_date=ex_s,
                amount=amount,
                destination="cash",
            )
            if row is None:
                continue
            _claim(db, kind="broker_div", key=str(broker.get("id")), symbol=symbol)
            adopted.add(str(broker.get("id")))
            _broker_credit(db, broker, symbol, ex_s)
            record_event(
                db,
                event_type="cash.distribution_skipped",
                summary=f"{symbol} {ex_s}: not credited to the bucket, the broker paid it",
                actor_type=ActorType.system,
                payload={**base, "reason": "broker credited", "per_share": per_share},
            )
            continue
        amount = round(per_share * qty, 2)
        row = _claim(
            db,
            kind="distribution",
            key=key,
            symbol=symbol,
            event_date=ex_s,
            amount=amount,
            destination="bucket",
        )
        if row is None:
            continue
        add_to_bucket(db, amount)
        record_event(
            db,
            event_type="cash.distribution",
            summary=f"{symbol} {ex_s}: distribution {per_share:g} x {qty:g} = {amount:.2f} credited",
            actor_type=ActorType.system,
            payload={
                **base,
                "per_share": per_share,
                "qty": qty,
                "amount": amount,
                "source": d.get("source"),
            },
        )
        credited += 1

    reclassified = _reclassify_late_broker_divs(db, divs, adopted)
    return {"credited": credited, "reclassified": reclassified}


def _reclassify_late_broker_divs(db: Session, divs: list[dict], adopted: set[str]) -> int:
    """A DIV activity can appear after the bucket was already credited (the
    broker pushed it later). Its cash is real: move that credit out of the
    bucket and into cash, so nothing is counted twice."""
    moved = 0
    for d in divs:
        div_id = str(d.get("id"))
        if div_id in adopted:
            continue
        paid = _parse(str(d.get("date") or ""))
        if paid is None:
            continue
        symbol = str(d.get("symbol", "")).upper()
        rows = db.scalars(
            select(CashIncome).where(
                CashIncome.kind == "distribution",
                CashIncome.symbol == symbol,
                CashIncome.destination == "bucket",
            )
        ).all()
        for row in rows:
            ex = _parse(row.event_date)
            if ex is None or not (ex <= paid <= ex + timedelta(days=_PAY_WINDOW_DAYS)):
                continue
            if _claim(db, kind="broker_div", key=div_id, symbol=symbol) is None:
                break
            adopted.add(div_id)
            add_to_bucket(db, -row.amount)
            old = row.amount
            row.destination = "cash"
            row.amount = round(float(d.get("net_amount") or 0.0), 2)
            _broker_credit(db, d, symbol, row.event_date, reclassified_from_bucket=old)
            moved += 1
            break
    return moved


# -------------------------------------------------------------------- entry


def sync_income(db: Session, today: date | None = None) -> dict:
    """One monitor pass: deduct new broker fees, credit due distributions.
    Does nothing without an enabled broker. A failure is logged and retried
    next pass; it never raises into the pass."""
    if not broker_enabled():
        return {}
    today = today or today_et()
    out: dict[str, Any] = {}
    stages: tuple[tuple[str, Callable[[Session, date], dict]], ...] = (
        ("fees", sync_fees),
        ("distributions", sync_distributions),
    )
    for name, stage in stages:
        try:
            out[name] = stage(db, today)
        except Exception as exc:
            logger.warning("income %s stage failed: %s", name, type(exc).__name__)
            out[name] = {"error": type(exc).__name__}
    return out
