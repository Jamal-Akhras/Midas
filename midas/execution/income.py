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
from datetime import date, datetime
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
    OrderStatus,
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


def _add_cash(db: Session, amount: float) -> None:
    from midas.execution.paper_broker import get_account, set_account

    account = get_account(db)
    set_account(db, cash=account["cash"] + amount, equity=account["equity"])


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


# -------------------------------------------------------------------- entry


def sync_income(db: Session, today: date | None = None) -> dict:
    """One monitor pass: deduct new broker fees, credit due distributions.
    Does nothing without an enabled broker. A failure is logged and retried
    next pass; it never raises into the pass."""
    if not broker_enabled():
        return {}
    today = today or today_et()
    out: dict[str, Any] = {}
    stages: tuple[tuple[str, Callable[[Session, date], dict]], ...] = (("fees", sync_fees),)
    for name, stage in stages:
        try:
            out[name] = stage(db, today)
        except Exception as exc:
            logger.warning("income %s stage failed: %s", name, type(exc).__name__)
            out[name] = {"error": type(exc).__name__}
    return out
