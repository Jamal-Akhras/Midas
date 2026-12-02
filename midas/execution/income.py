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
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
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
    utcnow,
)

logger = logging.getLogger(__name__)

BUCKET_KEY = "distributions_usd"
_MAX_PAGES = 50
# a broker DIV activity is dated its pay date, which follows the ex-date by
# days (SPY: about six weeks); without a matching pay date it settles the
# oldest credit still in the bucket. A symbol closed out longer ago than
# this is no longer asked about.
_RECENT_DAYS = 120
# the corporate-actions feed lists a distribution only once it is far enough
# along (SGOV's 1 Dec row was absent with end=today and present with a later
# end), so ask for future-dated rows; ex-dates after today are filtered out
_LOOKAHEAD_DAYS = 60
THROTTLE_KEY = "income_sync"
ALERT_KEY = "income_outage_alert"
_TIMEOUT = 10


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
            timeout=_TIMEOUT,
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
            timeout=_TIMEOUT,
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
                    **({"id": str(row["id"])} if row.get("id") else {}),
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
        frame = yf.Ticker(symbol).history(
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),
            actions=True,
            auto_adjust=False,
            timeout=_TIMEOUT,
        )
        if "Dividends" not in frame:
            logger.warning("yfinance has no dividend column for %s; skipped", symbol)
            continue
        for stamp, amount in frame["Dividends"].items():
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

    return utcnow().astimezone(ZoneInfo("America/New_York")).date()


def _et_date(ts: datetime) -> date:
    from zoneinfo import ZoneInfo

    return aware(ts).astimezone(ZoneInfo("America/New_York")).date()


def _session_reached() -> bool:
    """Has today's session opened? The credit is booked when the ex-date's
    session opens, so it and the price drop land in the same equity point
    instead of a bump overnight and a drop at the open."""
    try:
        from midas.scheduler.monitor import _minutes_since_open

        minutes = _minutes_since_open()
    except Exception:
        return True
    return minutes is None or minutes >= 0


def _claim(
    db: Session,
    *,
    kind: str,
    key: str,
    symbol: str = "",
    event_date: str = "",
    pay_date: str = "",
    amount: float = 0.0,
    destination: str = "none",
) -> bool:
    """Insert the unique row that licenses one application, or do nothing
    when the database already holds it. An insert-or-ignore in the caller's
    transaction (no savepoint): the claim commits with the cash or bucket
    effect and the audit event, or none of them does."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    now = utcnow()
    stmt = (
        insert(CashIncome)
        .values(
            id=uuid.uuid4(),
            created_at=now,
            updated_at=now,
            kind=kind,
            key=key,
            symbol=symbol,
            event_date=event_date,
            pay_date=pay_date,
            amount=amount,
            destination=destination,
        )
        .on_conflict_do_nothing(index_elements=["kind", "key"])
    )
    return db.execute(stmt).rowcount == 1


def _claims(db: Session, kind: str) -> dict[str, str]:
    """key -> destination for every claim of this kind."""
    return {
        k: d
        for k, d in db.execute(
            select(CashIncome.key, CashIncome.destination).where(CashIncome.kind == kind)
        )
    }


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
        if not _claim(
            db,
            kind="fee",
            key=activity_id,
            event_date=day.isoformat(),
            amount=amount,
            destination="cash",
        ):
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
    position. `orders` are shares fills only."""
    qty = 0.0
    for o in orders:
        if o.symbol != symbol or _et_date(o.filled_at) >= ex_date:
            continue
        qty += o.qty if o.side == OrderSide.buy else -o.qty
    return round(qty, 6)


def _traded_on(orders: list[Order], symbol: str, day: date) -> bool:
    return any(o.symbol == symbol and _et_date(o.filled_at) == day for o in orders)


def _group(known: list[dict]) -> list[dict]:
    """One entry per symbol and ex-date, whatever the source: the sum of that
    day's rows from the source that answered. One claim per (symbol, ex-date)
    is what keeps Alpaca's answer and yfinance's from both being credited."""
    groups: dict[tuple[str, str], dict] = {}
    for d in known:
        key = (d["symbol"], d["ex_date"])
        if key in groups:
            groups[key]["per_share"] += float(d["per_share"])
        else:
            groups[key] = {**d, "per_share": float(d["per_share"])}
    return sorted(groups.values(), key=lambda g: (g["ex_date"], g["symbol"]))


def _group_key(g: dict) -> str:
    return f"{g['symbol']}:{g['ex_date']}"


def _div_amount(d: dict) -> float:
    return round(float(d.get("net_amount") or 0.0), 2)


def _div_symbol(d: dict) -> str:
    return str(d.get("symbol", "")).upper()


def _broker_event(db: Session, d: dict, symbol: str, ex: str, **extra: Any) -> None:
    amount = _div_amount(d)
    record_event(
        db,
        event_type="cash.distribution_broker_credited",
        summary=f"{symbol} {ex or 'unmatched'}: the broker paid {amount:.2f} into cash; "
        "ledger cash adopts it",
        actor_type=ActorType.system,
        payload={
            "symbol": symbol,
            "ex_date": ex,
            "amount": amount,
            "activity_id": str(d.get("id")),
            "pay_date": str(d.get("date") or ""),
            **extra,
        },
    )


def _find_broker_div(
    divs: list[dict],
    div_claims: dict[str, str],
    done: dict[str, str],
    g: dict,
    siblings: list[dict],
) -> dict | None:
    """The broker DIV that pays distribution `g`: same symbol and pay date,
    else the DIV for which `g` is the oldest credit still unsettled (in the
    bucket, or this one about to be). A DIV already settled is not
    available."""
    ex, pay = _parse(g["ex_date"]), _parse(g.get("pay_date") or "")
    open_ex = sorted(
        e
        for e in (
            _parse(x["ex_date"])
            for x in siblings
            if _group_key(x) == _group_key(g) or done.get(_group_key(x)) == "bucket"
        )
        if e
    )
    sibling_pay = {_parse(x.get("pay_date") or "") for x in siblings}
    for d in divs:
        if _div_symbol(d) != g["symbol"] or div_claims.get(str(d.get("id"))) == "cash":
            continue
        paid = _parse(str(d.get("date") or ""))
        if paid is None:
            continue
        if pay is not None and paid == pay:
            return d
        eligible = [e for e in open_ex if e <= paid]
        if paid not in sibling_pay and eligible and eligible[0] == ex:
            return d
    return None


def sync_distributions(db: Session, today: date) -> dict:
    orders = _filled_shares(db)
    first_fill: dict[str, date] = {}
    for o in orders:
        day = _et_date(o.filled_at)
        if o.symbol not in first_fill or day < first_fill[o.symbol]:
            first_fill[o.symbol] = day
    if not first_fill:
        return {"credited": 0}
    net: dict[str, float] = {}
    last_fill: dict[str, date] = {}
    for o in orders:
        net[o.symbol] = net.get(o.symbol, 0.0) + (o.qty if o.side == OrderSide.buy else -o.qty)
        day = _et_date(o.filled_at)
        if o.symbol not in last_fill or day > last_fill[o.symbol]:
            last_fill[o.symbol] = day
    # still held, or closed out recently enough that a late-published ex-date
    # inside the holding window may still arrive; older names drop off
    asked = sorted(
        sym
        for sym in first_fill
        if net[sym] > 1e-9 or (today - last_fill[sym]).days <= _RECENT_DAYS
    )
    if not asked:
        return {"credited": 0}
    try:
        known = fetch_distributions(
            asked,
            min(first_fill[sym] for sym in asked),
            today + timedelta(days=_LOOKAHEAD_DAYS),
        )
        divs = fetch_div_activities()
    except Exception as exc:
        logger.warning(
            "distribution lookup failed (%s); the credit waits for a later pass",
            type(exc).__name__,
        )
        return {"error": type(exc).__name__}

    groups = _group(known)
    done = _claims(db, "distribution")
    div_claims = _claims(db, "broker_div")
    reached = _session_reached()
    credited = 0
    for g in groups:
        symbol, ex_s = g["symbol"], g["ex_date"]
        ex = _parse(ex_s)
        key = _group_key(g)
        if ex is None or key in done or symbol not in first_fill:
            continue
        if ex > today or (ex == today and not reached):
            continue  # not yet: the session has not opened on the ex-date
        pay_s = g.get("pay_date") or ""
        qty = held_before(orders, symbol, ex)
        per_share = float(g["per_share"])
        base = {"symbol": symbol, "ex_date": ex_s, "pay_date": pay_s or None}
        if qty <= 1e-9:
            if not _traded_on(orders, symbol, ex):
                continue  # not held and not traded around it: nothing to say
            if not _claim(
                db, kind="distribution", key=key, symbol=symbol, event_date=ex_s, pay_date=pay_s
            ):
                continue
            record_event(
                db,
                event_type="cash.distribution_skipped",
                summary=f"{symbol} {ex_s}: not credited, nothing held before the ex-date",
                actor_type=ActorType.system,
                payload={**base, "reason": "nothing held", "per_share": per_share},
            )
            continue
        siblings = [x for x in groups if x["symbol"] == symbol]
        broker = _find_broker_div(divs, div_claims, done, g, siblings)
        if broker is not None:
            amount = _div_amount(broker)
            if not _claim(
                db,
                kind="distribution",
                key=key,
                symbol=symbol,
                event_date=ex_s,
                pay_date=pay_s,
                amount=amount,
                destination="cash",
            ):
                continue
            div_id = str(broker.get("id"))
            if div_claims.get(div_id) == "unmatched":  # its cash is already in
                row = db.scalar(
                    select(CashIncome).where(
                        CashIncome.kind == "broker_div", CashIncome.key == div_id
                    )
                )
                row.destination = "cash"
            else:
                _claim(
                    db,
                    kind="broker_div",
                    key=div_id,
                    symbol=symbol,
                    event_date=str(broker.get("date") or "")[:10],
                    amount=amount,
                    destination="cash",
                )
                _add_cash(db, amount)
            div_claims[div_id] = "cash"
            _broker_event(db, broker, symbol, ex_s)
            record_event(
                db,
                event_type="cash.distribution_skipped",
                summary=f"{symbol} {ex_s}: not credited to the bucket, the broker paid it",
                actor_type=ActorType.system,
                payload={**base, "reason": "broker credited", "per_share": per_share},
            )
            continue
        amount = round(per_share * qty, 2)
        if not _claim(
            db,
            kind="distribution",
            key=key,
            symbol=symbol,
            event_date=ex_s,
            pay_date=pay_s,
            amount=amount,
            destination="bucket",
        ):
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
                "source": g.get("source"),
            },
        )
        credited += 1

    moved, unmatched = _adopt_broker_divs(db, divs, div_claims)
    return {"credited": credited, "reclassified": moved, "unmatched_div": unmatched}


def _adopt_broker_divs(
    db: Session, divs: list[dict], div_claims: dict[str, str]
) -> tuple[int, int]:
    """Every broker DIV activity not yet adopted goes into ledger cash, once
    (idempotent on its activity id), so ledger cash matches the broker's. A
    DIV that pays a distribution already credited to the bucket (matched by
    symbol and pay date, else the nearest earlier ex-date) takes that credit
    out of the bucket, so nothing counts twice; any other is adopted as
    unmatched and logged as such."""
    moved = unmatched = 0
    for d in divs:
        div_id = str(d.get("id") or "")
        amount = _div_amount(d)
        if not div_id or div_id in div_claims or amount == 0.0:
            continue
        paid = _parse(str(d.get("date") or ""))
        symbol = _div_symbol(d)
        rows = (
            db.scalars(
                select(CashIncome).where(
                    CashIncome.kind == "distribution", CashIncome.symbol == symbol
                )
            ).all()
            if paid is not None
            else []
        )
        match = next((r for r in rows if paid and _parse(r.pay_date) == paid), None)
        if match is not None and match.destination != "bucket":
            match = None  # that distribution is already settled in cash
        if match is None and paid is not None:
            # no pay-date match: the oldest credit still in the bucket
            unsettled = [
                r
                for r in rows
                if r.destination == "bucket" and (_parse(r.event_date) or paid) <= paid
            ]
            match = min(unsettled, key=lambda r: r.event_date, default=None)
        destination = "cash" if match is not None else "unmatched"
        if not _claim(
            db,
            kind="broker_div",
            key=div_id,
            symbol=symbol,
            event_date=paid.isoformat() if paid else "",
            amount=amount,
            destination=destination,
        ):
            continue
        div_claims[div_id] = destination
        _add_cash(db, amount)
        if match is not None:
            add_to_bucket(db, -match.amount)
            was = match.amount
            match.destination = "cash"
            match.amount = amount
            _broker_event(db, d, symbol, match.event_date, reclassified_from_bucket=was)
            moved += 1
        else:
            _broker_event(db, d, symbol, "", matched=False)
            unmatched += 1
    return moved, unmatched


# -------------------------------------------------------------------- entry


def sync_income(db: Session, today: date | None = None, *, commit: bool = False) -> dict:
    """Deduct new broker fees, credit due distributions, adopt broker DIVs.
    Does nothing without an enabled broker. The caller owns the transaction
    unless `commit` is set, in which case each stage commits on success and
    rolls back on any error. A failure is logged and retried on a later
    pass; it never raises."""
    if not broker_enabled():
        return {}
    today = today or today_et()
    stages: dict[str, Callable[[Session, date], dict]] = {
        "fees": sync_fees,
        "distributions": sync_distributions,
    }
    out: dict[str, Any] = {}
    for name, stage in stages.items():
        try:
            out[name] = stage(db, today)
            if commit:
                db.commit()
        except Exception as exc:
            logger.warning("income %s stage failed: %s", name, type(exc).__name__)
            db.rollback()
            out[name] = {"error": type(exc).__name__}
        if "error" in out[name]:
            try:
                _outage_alert(db, name, out[name]["error"], today)
                if commit:
                    db.commit()
            except Exception:
                db.rollback()
                logger.warning("income outage alert failed")
    return out


def _outage_alert(db: Session, stage: str, why: str, today: date) -> None:
    """One ops.alert per New York day while a stage keeps failing. The day's
    marker lives in system_state, so a restart does not alert twice."""
    row = db.get(SystemState, ALERT_KEY)
    marked = dict(row.value or {}) if row else {}
    if marked.get(stage) == today.isoformat():
        return
    record_event(
        db,
        event_type="ops.alert",
        summary=f"income sync stage '{stage}' is failing ({why}); retrying every pass",
        actor_type=ActorType.system,
        payload={"stage": stage, "why": why, "day": today.isoformat()},
    )
    marked[stage] = today.isoformat()
    if row is None:
        db.add(SystemState(key=ALERT_KEY, value=marked))
    else:
        row.value = marked
    db.flush()


def run_income_sync(
    session_factory: Callable[[], Session],
    *,
    today: date | None = None,
    min_interval_minutes: int = 60,
) -> dict:
    """What the monitor calls, after the stop layer: its own database
    session (the pass's session is never touched, so a failure here cannot
    leave it in a failed state), at most once an hour, and it never raises."""
    try:
        if not broker_enabled():
            return {}
        with session_factory() as db:
            row = db.get(SystemState, THROTTLE_KEY)
            last = (row.value or {}).get("at") if row else None
            if last:
                try:
                    age = utcnow() - aware(datetime.fromisoformat(last))
                    if age < timedelta(minutes=min_interval_minutes):
                        return {"skipped": "throttled"}
                except ValueError:
                    pass
            out = sync_income(db, today, commit=True)
            if not any("error" in (v or {}) for v in out.values()):
                value = {"at": utcnow().isoformat()}
                if row is None:
                    db.add(SystemState(key=THROTTLE_KEY, value=value))
                else:
                    row.value = value
                db.commit()
            return out
    except Exception as exc:
        logger.warning("income sync failed: %s", type(exc).__name__)
        return {"error": type(exc).__name__}
