"""Paper broker: a built-in simulator (default) with the same interface an
Alpaca-paper adapter would implement. Fills at the current tool-sourced
price; every fill is a snapshot-backed, audited event.

There is NO real-money broker in this codebase. That is non-negotiable #1:
the real-order code path does not exist until the L3 statistical bar is met.
"""

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from midas.audit import record_event
from midas.execution import income
from midas.models import (
    SWING_BOOK,
    ActorType,
    Broker,
    Instrument,
    Order,
    OrderReason,
    OrderSide,
    OrderStatus,
    Position,
    PositionStatus,
    SystemState,
    ThesisStatus,
    TradeThesis,
    utcnow,
)
from midas.tools.base import ToolContext
from midas.tools.registry import TOOLS

logger = logging.getLogger(__name__)

ACCOUNT_KEY = "paper_account"


def starting_cash() -> float:
    from midas.config import settings

    return settings.paper_starting_cash


def get_account(db: Session) -> dict[str, Any]:
    row = db.get(SystemState, ACCOUNT_KEY)
    if row is None:
        row = SystemState(
            key=ACCOUNT_KEY, value={"cash": starting_cash(), "equity": starting_cash()}
        )
        db.add(row)
        db.flush()
    return income.with_total(row.value)


def set_account(db: Session, *, cash: float, equity: float) -> None:
    row = db.get(SystemState, ACCOUNT_KEY)
    value = {**(row.value if row else {}), "cash": round(cash, 2), "equity": round(equity, 2)}
    if row is None:
        db.add(SystemState(key=ACCOUNT_KEY, value=value))
    else:
        row.value = value
    db.flush()


def mark_price(db: Session, order: Order) -> float:
    """Current fill price from the market-data tools (snapshotted).
    Options fill at chain mid for the exact contract."""
    ctx = ToolContext(db, ticker=order.symbol.split("_")[0])
    execute = ctx.executor(TOOLS)
    if order.instrument == Instrument.shares:
        quote = execute("get_quote", {"ticker": order.symbol})["data"]
        return float(quote["price"])
    underlying, detail = _parse_option_symbol(order.symbol)
    chain = execute("get_options_chain", {"ticker": underlying})["data"]

    def mid_of(strike: float) -> float:
        for c in chain:
            if (
                c["expiry"] == detail["expiry"]
                and c["type"] == detail["type"]
                and float(c["strike"]) == strike
            ):
                return float(c["mid"])
        raise LookupError(f"contract {order.symbol} not found in current chain")

    price = mid_of(detail["strike"])
    if detail.get("short_strike") is not None:
        # debit spread marked at net debit (long mid - short mid)
        price = max(price - mid_of(detail["short_strike"]), 0.01)
    return round(price, 4)


def occ_symbol(underlying: str, expiry_iso: str, opt_type: str, strike: float) -> str:
    """OCC option symbol: AAPL 2025-01-17 call 190.0 -> AAPL250117C00190000."""
    y, m, d = expiry_iso.split("-")
    cp = "C" if opt_type == "call" else "P"
    return f"{underlying.upper()}{y[2:]}{m}{d}{cp}{int(round(strike * 1000)):08d}"


_options_level_cache: dict = {"at": 0.0, "level": None}


def alpaca_options_level() -> int | None:
    """The paper account's options trading level (cached 10 min).
    Spreads need Level 3; long singles need Level 2."""
    import time as _time

    import httpx

    from midas.config import settings

    if _time.monotonic() - _options_level_cache["at"] < 600:
        return _options_level_cache["level"]
    level = None
    if settings.alpaca_api_key and settings.alpaca_api_secret:
        try:
            r = httpx.get(
                f"{settings.alpaca_paper_base_url}/v2/account",
                headers=_alpaca_headers(),
                timeout=15,
            )
            if r.status_code == 200:
                level = int(r.json().get("options_trading_level") or 0)
        except Exception as exc:
            logger.warning("options level check failed: %s", type(exc).__name__)
    _options_level_cache.update(at=_time.monotonic(), level=level)
    return level


def option_order_payload(order: Order, net_mid: float) -> dict | None:
    """Alpaca order payload for an internal option order: plain limit for
    single legs, order_class=mleg for debit spreads (entry: buy_to_open long
    + sell_to_open short; exit: the *_to_close inverse). None if unpriceable."""
    underlying, detail = _parse_option_symbol(order.symbol)
    entry = order.side == OrderSide.buy
    limit = round(net_mid * (1.02 if entry else 0.98), 2)
    if limit <= 0:
        return None
    long_sym = occ_symbol(underlying, detail["expiry"], detail["type"], detail["strike"])
    base = {
        "qty": str(int(order.qty)),
        "type": "limit",
        "limit_price": f"{limit:.2f}",
        "time_in_force": "day",
        "client_order_id": str(order.id),
    }
    if detail.get("short_strike") is None:
        return {**base, "symbol": long_sym, "side": "buy" if entry else "sell"}
    short_sym = occ_symbol(underlying, detail["expiry"], detail["type"], detail["short_strike"])
    if entry:
        legs = [
            {"symbol": long_sym, "ratio_qty": "1", "side": "buy", "position_intent": "buy_to_open"},
            {
                "symbol": short_sym,
                "ratio_qty": "1",
                "side": "sell",
                "position_intent": "sell_to_open",
            },
        ]
    else:
        legs = [
            {
                "symbol": long_sym,
                "ratio_qty": "1",
                "side": "sell",
                "position_intent": "sell_to_close",
            },
            {
                "symbol": short_sym,
                "ratio_qty": "1",
                "side": "buy",
                "position_intent": "buy_to_close",
            },
        ]
    return {**base, "order_class": "mleg", "legs": legs}


def _mirror_option_to_alpaca(order: Order, net_mid: float) -> tuple[float, str, float] | None:
    """Submit an option order (single or mleg spread) to the REAL Alpaca
    paper account. Returns (net fill price per contract, alpaca_order_id)
    or None - the caller then fails closed or simulates per config."""
    import time as _time

    import httpx

    from midas.config import settings

    if not (
        settings.alpaca_api_key
        and settings.alpaca_api_secret
        and settings.alpaca_mirror_orders
        and settings.alpaca_mirror_options
    ):
        return None
    _, detail = _parse_option_symbol(order.symbol)
    needed = 3 if detail.get("short_strike") is not None else 2
    level = alpaca_options_level()
    if level is None or level < needed:
        logger.warning("options mirror needs level %s, account has %s; sim used", needed, level)
        return None
    payload = option_order_payload(order, net_mid)
    if payload is None:
        return None
    base = settings.alpaca_paper_base_url
    try:
        r = httpx.post(f"{base}/v2/orders", json=payload, headers=_alpaca_headers(), timeout=15)
        if r.status_code not in (200, 201):
            logger.warning("alpaca option mirror rejected (%s): %s", r.status_code, r.text[:200])
            return None
        alpaca_id = r.json()["id"]
        for _ in range(8):
            _time.sleep(1)
            o = httpx.get(
                f"{base}/v2/orders/{alpaca_id}", headers=_alpaca_headers(), timeout=15
            ).json()
            status = o.get("status")
            if status == "filled":
                filled_qty = float(o.get("filled_qty") or order.qty)
                return float(o["filled_avg_price"]), alpaca_id, filled_qty
            if status in ("canceled", "rejected", "expired"):
                logger.warning("alpaca option order %s: %s", alpaca_id, status)
                return None
        httpx.delete(f"{base}/v2/orders/{alpaca_id}", headers=_alpaca_headers(), timeout=15)
        logger.warning("alpaca option order %s unfilled; cancelled", alpaca_id)
        return None
    except Exception as exc:
        logger.warning("alpaca option mirror failed: %s", type(exc).__name__)
        return None


def option_symbol(
    underlying: str, expiry: str, opt_type: str, strike: float, short_strike: float | None = None
) -> str:
    """Readable internal option symbol: TICKER_YYYY-MM-DD_call_185.0 (long)
    or ..._185.0x200.0 (debit spread). Human-auditable; swap for OCC format
    when a real chain needs it."""
    tail = f"{strike}" if short_strike is None else f"{strike}x{short_strike}"
    return f"{underlying}_{expiry}_{opt_type}_{tail}"


def _parse_option_symbol(symbol: str) -> tuple[str, dict]:
    underlying, expiry, opt_type, strikes = symbol.split("_")
    if "x" in strikes:
        long_s, short_s = strikes.split("x")
        return underlying, {
            "expiry": expiry,
            "type": opt_type,
            "strike": float(long_s),
            "short_strike": float(short_s),
        }
    return underlying, {
        "expiry": expiry,
        "type": opt_type,
        "strike": float(strikes),
        "short_strike": None,
    }


def _alpaca_headers() -> dict:
    from midas.config import settings

    return {
        "APCA-API-KEY-ID": settings.alpaca_api_key,
        "APCA-API-SECRET-KEY": settings.alpaca_api_secret,
    }


class BrokerOrderUnresolved(Exception):
    """An Alpaca order whose final state could not be established (the
    cancel failed and the order still reads live, or it could not be read).
    It may fill later, so the ledger must not treat it as 'unfilled'."""

    def __init__(self, message: str, alpaca_id: str = "") -> None:
        super().__init__(message)
        self.alpaca_id = alpaca_id


class BrokerAuthFailed(Exception):
    """Alpaca answered 401: the keys are wrong or rotated. Nothing was
    placed, nothing about the order is wrong, and every order will fail the
    same way until an operator fixes the keys."""


class BrokerOrderRejected(Exception):
    """Alpaca refused the order outright (a 4xx other than 408/429): nothing
    is held at the broker and retrying the same order will not change it."""


_DEAD_STATUSES = ("canceled", "expired", "rejected", "done_for_day")

# Every wait on the mirror path is bounded by these constants so that a
# rebalance cannot outlast the monitor's pass lock (25 minutes) and delay the
# stop-breach exits that run after it. httpx applies a float timeout PER PHASE
# (connect, write, read, pool), so one request can take the SUM of the phases,
# not one timeout; REQUEST_WORST_S is that sum. Worst case for ONE order, every
# wait hit: submit (SUBMIT_WORST_S) + lookup (3 requests, 2 pauses of 1 s) + poll
# (8 x (1 s sleep + 1 request)) + settle (4 x (delete + read + 1 s sleep)).
# Resolving an earlier unresolved order in the same symbol first adds a lookup
# and a settle (RESOLVER_WORST_CASE_S). core.REBALANCE_WAIT_BUDGET_S stops a
# rebalance starting new orders once it has waited long enough, which is what
# keeps a whole rebalance inside the lock (see worst_case_rebalance_wait_s).
HTTP_CONNECT_S = 2
HTTP_READ_S = 3
SUBMIT_READ_S = 10  # the order POST itself is allowed to be slow
HTTP_WRITE_S = 1
HTTP_POOL_S = 1
REQUEST_WORST_S = HTTP_CONNECT_S + HTTP_READ_S + HTTP_WRITE_S + HTTP_POOL_S
SUBMIT_WORST_S = HTTP_CONNECT_S + SUBMIT_READ_S + HTTP_WRITE_S + HTTP_POOL_S
LOOKUP_TRIES = 3
LOOKUP_PAUSE_S = 1
POLL_TRIES = 8  # one second apart: the 8-second wait for a fill
SETTLE_TRIES = 4
LOOKUP_WORST_CASE_S = LOOKUP_TRIES * REQUEST_WORST_S + (LOOKUP_TRIES - 1) * LOOKUP_PAUSE_S
SETTLE_WORST_CASE_S = SETTLE_TRIES * (2 * REQUEST_WORST_S + 1)
RESOLVER_WORST_CASE_S = LOOKUP_WORST_CASE_S + SETTLE_WORST_CASE_S
WORST_CASE_ORDER_WAIT_S = (
    SUBMIT_WORST_S + LOOKUP_WORST_CASE_S + POLL_TRIES * (1 + REQUEST_WORST_S) + SETTLE_WORST_CASE_S
)
SWEEP_MAX_ORDERS = 3  # unresolved orders one monitor pass will look at


def worst_case_order_with_resolver_s() -> int:
    return WORST_CASE_ORDER_WAIT_S + RESOLVER_WORST_CASE_S


def _timeout(read_s: float = HTTP_READ_S):
    import httpx

    return httpx.Timeout(connect=HTTP_CONNECT_S, read=read_s, write=HTTP_WRITE_S, pool=HTTP_POOL_S)


def _broker_time(value) -> "datetime | None":
    """Alpaca's RFC 3339 timestamp (nanosecond fractions, Z suffix) as an
    aware UTC datetime, or None when absent or unparsable."""
    import re as _re
    from datetime import UTC, datetime

    if not value or not isinstance(value, str):
        return None
    text = _re.sub(r"(\.\d{6})\d+", r"\1", value.strip().replace("Z", "+00:00"))
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _fill_of(o: dict, alpaca_id: str) -> tuple[float, str, float] | None:
    """The fill an ended order left behind: a partial fill before a cancel is
    still a fill, booked at the quantity the broker actually filled."""
    filled_qty = float(o.get("filled_qty") or 0)
    if filled_qty > 0 and o.get("filled_avg_price"):
        return float(o["filled_avg_price"]), alpaca_id, filled_qty
    return None


def _lookup_order(base: str, client_order_id: str) -> dict | None:
    """Alpaca's record of an order by our client id, or None once it has
    answered 404 on every try (a request that timed out can register a moment
    after the first 404, hence the retries). Any other outcome on the last
    try raises BrokerOrderUnresolved."""
    import time as _time

    import httpx

    outcome = "no answer"
    for attempt in range(LOOKUP_TRIES):
        if attempt:
            _time.sleep(LOOKUP_PAUSE_S)
        try:
            r = httpx.get(
                f"{base}/v2/orders:by_client_order_id",
                params={"client_order_id": client_order_id},
                headers=_alpaca_headers(),
                timeout=_timeout(),
            )
            if r.status_code == 200:
                return dict(r.json())
            outcome = "absent" if r.status_code == 404 else f"http {r.status_code}"
        except Exception as exc:
            outcome = type(exc).__name__
            logger.warning("alpaca order lookup failed: %s", outcome)
    if outcome == "absent":
        return None
    raise BrokerOrderUnresolved(f"{client_order_id}: lookup failed ({outcome})")


def _lookup_alpaca_id(base: str, client_order_id: str) -> str | None:
    """The Alpaca id of an order by our client id, or None if Alpaca has
    never heard of it."""
    o = _lookup_order(base, client_order_id)
    return None if o is None else str(o["id"])


def _lookup_after_unknown_submit(base: str, client_order_id: str) -> str:
    """The Alpaca id of an order whose submit may have been received. A 404
    here does NOT mean the order does not exist: a slow submit can register
    after the lookups, so 'absent' is unresolved, flagged so that the guard
    and the sweep look again (a later 404 clears it)."""
    alpaca_id = _lookup_alpaca_id(base, client_order_id)
    if alpaca_id is None:
        raise BrokerOrderUnresolved(
            f"{client_order_id}: submit outcome unknown and the order is not visible yet"
        )
    return alpaca_id


def _submit_order(base: str, payload: dict, client_order_id: str) -> str | None:
    """POST the order and return its Alpaca id, or None when Alpaca holds
    nothing for it. Where the request may have reached Alpaca (read timeout,
    5xx, a 2xx without a parsable id) the order is looked up by client id
    before concluding anything: a gateway error can follow an accepted order.
    An 'absent' lookup after such an unknown outcome is still unresolved. A
    request that provably never left (connect error) and a 429 need no
    lookup. A 401 raises BrokerAuthFailed (bad keys: retried and alerted, not a
    refusal of the order). Other 4xx, 403 included, raise BrokerOrderRejected:
    Alpaca's 403 body is a buying-power refusal, and nothing in it reliably
    separates an authentication 403, so every 403 is terminal."""
    import httpx

    try:
        r = httpx.post(
            f"{base}/v2/orders",
            json=payload,
            headers=_alpaca_headers(),
            timeout=_timeout(SUBMIT_READ_S),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        logger.warning("alpaca mirror submit not sent: %s", type(exc).__name__)
        return None
    except Exception as exc:
        logger.warning("alpaca mirror submit failed: %s", type(exc).__name__)
        return _lookup_after_unknown_submit(base, client_order_id)
    if r.status_code in (200, 201):
        try:
            return str(r.json()["id"])
        except Exception:
            logger.warning("alpaca mirror submit: unparsable 2xx body")
            return _lookup_after_unknown_submit(base, client_order_id)
    logger.warning("alpaca mirror rejected (%s): %s", r.status_code, r.text[:200])
    if r.status_code == 429:
        return None  # rate limited: the order was not processed
    if r.status_code == 401:
        raise BrokerAuthFailed(f"alpaca refused the credentials (401): {r.text[:120]}")
    if 400 <= r.status_code < 500 and r.status_code != 408:
        raise BrokerOrderRejected(f"alpaca refused the order ({r.status_code}): {r.text[:120]}")
    return _lookup_after_unknown_submit(base, client_order_id)


def _cancel_and_settle(base: str, alpaca_id: str) -> tuple[float, str, float] | None:
    """Cancel an order that has not filled and read its final state. A fill
    that landed first (Alpaca refuses the cancel) or a partial fill comes
    back as a fill; an order confirmed dead with nothing filled returns None;
    an order whose state cannot be established within SETTLE_TRIES raises
    BrokerOrderUnresolved. A 204 on cancel only means the request was
    accepted (the order can sit in pending_cancel), so the cancel is re-sent
    while the order reads live, except while it is pending_cancel."""
    import time as _time

    import httpx

    status = None
    for _ in range(SETTLE_TRIES):
        if status != "pending_cancel":
            try:
                httpx.delete(
                    f"{base}/v2/orders/{alpaca_id}",
                    headers=_alpaca_headers(),
                    timeout=_timeout(),
                )
            except Exception as exc:  # the read below decides whether it is still live
                logger.warning("alpaca cancel failed: %s", type(exc).__name__)
        try:
            o = httpx.get(
                f"{base}/v2/orders/{alpaca_id}", headers=_alpaca_headers(), timeout=_timeout()
            ).json()
        except Exception as exc:
            logger.warning("alpaca order read failed: %s", type(exc).__name__)
            o = {}
        status = o.get("status")
        if status == "filled" or status in _DEAD_STATUSES:
            fill = _fill_of(o, alpaca_id)
            if fill is None:
                logger.warning("alpaca mirror order %s unfilled; cancelled", alpaca_id)
            return fill
        _time.sleep(1)
    raise BrokerOrderUnresolved(f"{alpaca_id}: still live or unreadable after cancel", alpaca_id)


def _mirror_to_alpaca(order: Order) -> tuple[float, str, float] | None:
    """Submit an equity order to the REAL Alpaca paper account and wait
    briefly for the fill. Returns (fill_price, alpaca_order_id, filled_qty)
    or None (market closed, unreachable, confirmed unfilled) - the caller then
    falls back to the internal simulator, or rejects it where broker fills
    are required. The filled quantity comes back because fractional orders go
    out rounded to Alpaca's three decimals, and because a cancelled order can
    have part-filled; the ledger must record the broker's number. Raises
    BrokerOrderRejected (Alpaca refused it: nothing held) or
    BrokerOrderUnresolved (the order may still be live or filled). Paper
    account only; this module has no concept of a real-money endpoint."""
    import time as _time

    import httpx

    from midas.config import settings

    if not (
        settings.alpaca_api_key and settings.alpaca_api_secret and settings.alpaca_mirror_orders
    ):
        return None
    if order.instrument != Instrument.shares:
        return None  # options stay on the internal simulator
    fractional = abs(order.qty - round(order.qty)) > 1e-9
    payload = {
        "symbol": order.symbol,
        "qty": str(int(order.qty)) if not fractional else str(round(order.qty, 3)),
        "side": order.side.value,
        "time_in_force": "day",
        # fractional orders are market-only at Alpaca; the internal limit
        # check against the entry zone still gates BEFORE we get here
        "type": ("limit" if order.limit_price is not None and not fractional else "market"),
        "client_order_id": str(order.id),  # exact reconciliation key
    }
    if order.limit_price is not None and not fractional:
        payload["limit_price"] = str(round(order.limit_price, 2))
    base = settings.alpaca_paper_base_url
    alpaca_id = _submit_order(base, payload, str(order.id))
    if alpaca_id is None:
        return None
    try:
        for _ in range(POLL_TRIES):
            _time.sleep(1)
            o = httpx.get(
                f"{base}/v2/orders/{alpaca_id}", headers=_alpaca_headers(), timeout=_timeout()
            ).json()
            status = o.get("status")
            if status == "filled":
                filled_qty = float(o.get("filled_qty") or order.qty)
                return float(o["filled_avg_price"]), alpaca_id, filled_qty
            if status in _DEAD_STATUSES:
                logger.warning("alpaca mirror order %s: %s", alpaca_id, status)
                return _fill_of(o, alpaca_id)
    except Exception as exc:
        logger.warning("alpaca mirror poll failed: %s", type(exc).__name__)
    # no answer in time (market closed, illiquid) or the polling broke: the
    # order may still be live, so cancel it and read what it ended as
    return _cancel_and_settle(base, alpaca_id)


def effective_stop(db: Session, position: Position) -> float | None:
    """The live stop: the position's (possibly ratcheted) stop, falling
    back to the thesis stop for positions opened before ratcheting existed."""
    if position.stop_price:
        return position.stop_price
    thesis = db.get(TradeThesis, position.thesis_id)
    return thesis.stop_price if thesis else None


def _cancel_standing_stop(db: Session, position_id) -> bool | None:
    """Cancel the resting Alpaca stop before any other sell of the same
    shares - Alpaca holds shares against open orders, so a mirrored sell
    would otherwise be rejected (or worse, both could fill)."""
    import httpx
    from sqlalchemy import select as _select

    from midas.config import settings
    from midas.models import StandingStop

    row = db.scalar(
        _select(StandingStop).where(StandingStop.position_id == position_id, StandingStop.active)
    )
    if row is None:
        return False
    confirmed = False
    try:
        r = httpx.delete(
            f"{settings.alpaca_paper_base_url}/v2/orders/{row.alpaca_order_id}",
            headers=_alpaca_headers(),
            timeout=15,
        )
        if r.status_code in (200, 204, 404):
            confirmed = True  # cancelled, or unknown to the broker
        else:
            # 422 etc: order not cancelable - check whether it is terminal
            o = httpx.get(
                f"{settings.alpaca_paper_base_url}/v2/orders/{row.alpaca_order_id}",
                headers=_alpaca_headers(),
                timeout=15,
            ).json()
            if o.get("status") in ("canceled", "expired", "rejected", "filled"):
                confirmed = True  # already dead (a fill is booked by sync)
    except Exception as exc:
        logger.warning("standing stop cancel unconfirmed: %s", type(exc).__name__)
    if not confirmed:
        return None  # stop may still be LIVE - the caller must abort the exit
    row.active = False
    db.flush()
    return True


def _restore_standing_stop(db: Session, position_id) -> None:
    """An exit failed AFTER its standing stop was cancelled. An open
    position without its stop is an operational emergency: put the stop
    back NOW, and if that also fails, scream in the audit log."""
    import httpx
    from sqlalchemy import select as _select

    from midas.config import settings
    from midas.models import StandingStop

    position = db.get(Position, position_id)
    if position is None or position.status != PositionStatus.open:
        return
    stop = effective_stop(db, position)
    row = db.scalar(_select(StandingStop).where(StandingStop.position_id == position_id))
    ok = False
    if stop and stop > 0:
        cid = f"ssr-{position_id.hex[:16]}-{int(utcnow().timestamp())}"
        try:
            r = httpx.post(
                f"{settings.alpaca_paper_base_url}/v2/orders",
                json={
                    "symbol": position.symbol,
                    "qty": str(int(position.qty)),
                    "side": "sell",
                    "type": "stop",
                    "stop_price": str(round(stop, 2)),
                    "time_in_force": "gtc",
                    "client_order_id": cid,
                },
                headers=_alpaca_headers(),
                timeout=15,
            )
            if r.status_code in (200, 201):
                oid = r.json()["id"]
                if row is None:
                    db.add(
                        StandingStop(
                            position_id=position_id,
                            alpaca_order_id=oid,
                            stop_price=round(stop, 2),
                            qty=position.qty,
                        )
                    )
                else:
                    row.alpaca_order_id, row.stop_price = oid, round(stop, 2)
                    row.qty, row.active = position.qty, True
                ok = True
        except Exception as exc:
            logger.warning("standing stop restore failed: %s", type(exc).__name__)
    record_event(
        db,
        event_type="stop.restored" if ok else "ops.alert",
        summary=(
            f"{position.symbol}: standing stop re-placed after failed exit"
            if ok
            else f"{position.symbol}: OPEN POSITION WITHOUT STANDING STOP - "
            f"exit failed and stop restore also failed; intervene"
        ),
        actor_type=ActorType.system,
        subject_type="position",
        subject_id=position_id,
    )
    db.flush()


def _close_from_standing_stop(db: Session, position: Position, price: float, row) -> None:
    """Alpaca's resting stop filled while we weren't looking: book the
    exit into the ledger at Alpaca's fill price. No new order is sent."""
    thesis = db.get(TradeThesis, position.thesis_id)
    order = Order(
        thesis_id=position.thesis_id,
        position_id=position.id,
        side=OrderSide.sell,
        instrument=position.instrument,
        symbol=position.symbol,
        qty=position.qty,
        reason=OrderReason.exit,
        approved_by="standing_stop(alpaca)",
        status=OrderStatus.filled,
        filled_price=price,
        broker=Broker.alpaca_paper,
    )
    order.filled_at = utcnow()
    db.add(order)
    db.flush()
    account = get_account(db)
    set_account(db, cash=account["cash"] + price * position.qty, equity=account["equity"])
    row.active = False
    record_event(
        db,
        event_type="stop.standing_filled",
        summary=f"{position.symbol}: Alpaca standing stop filled @ {price}",
        actor_type=ActorType.system,
        subject_type="position",
        subject_id=position.id,
        payload={"price": price, "qty": position.qty},
    )
    apply_fill_to_position(db, order, thesis)


def sync_standing_stops(db: Session) -> dict:
    """Ensure every open shares position has a GTC stop order resting at
    the real Alpaca paper account at its current effective stop. Detects
    stops that filled while the monitor was down and books those exits."""
    import httpx
    from sqlalchemy import select as _select

    from midas.config import settings
    from midas.models import StandingStop

    if not (
        settings.alpaca_api_key
        and settings.alpaca_api_secret
        and settings.alpaca_mirror_orders
        and settings.alpaca_standing_stops
    ):
        return {"enabled": False}
    base = settings.alpaca_paper_base_url
    summary = {"enabled": True, "placed": 0, "replaced": 0, "filled": 0}
    open_shares = [
        p
        for p in db.scalars(
            _select(Position).where(
                Position.status == PositionStatus.open,
                Position.instrument == Instrument.shares,
                Position.book == SWING_BOOK,
            )
        )
    ]
    rows = {r.position_id: r for r in db.scalars(_select(StandingStop))}

    summary["skipped_fractional"] = 0
    for p in open_shares:
        if abs(p.qty - round(p.qty)) > 1e-9:
            # no fractional stop orders at Alpaca: the monitor's stop layer
            # covers these positions (accepted trade-off of notional sizing)
            summary["skipped_fractional"] += 1
            continue
        stop = effective_stop(db, p)
        if not stop or stop <= 0:
            continue
        row = rows.get(p.id)
        if row is not None and row.active:
            try:
                o = httpx.get(
                    f"{base}/v2/orders/{row.alpaca_order_id}", headers=_alpaca_headers(), timeout=15
                ).json()
            except Exception as exc:
                logger.warning(
                    "standing stop check failed for %s: %s", p.symbol, type(exc).__name__
                )
                continue
            status = o.get("status", "")
            if status == "filled":
                _close_from_standing_stop(db, p, float(o.get("filled_avg_price") or stop), row)
                summary["filled"] += 1
                continue
            if status in ("canceled", "rejected", "expired"):
                row.active = False  # re-place below
            elif abs(row.stop_price - stop) < 0.01 and abs(row.qty - p.qty) < 1e-9:
                continue  # resting and correct
            else:
                try:
                    httpx.delete(
                        f"{base}/v2/orders/{row.alpaca_order_id}",
                        headers=_alpaca_headers(),
                        timeout=15,
                    )
                except Exception as exc:
                    logger.warning("standing stop replace-cancel failed: %s", type(exc).__name__)
                    continue
                row.active = False
                summary["replaced"] += 1
        # deterministic id: if a crash lost our record of a placed stop,
        # Alpaca rejects the duplicate and we ADOPT the original instead
        # of resting a second sell order.
        cid = f"ss-{p.id.hex[:20]}-{int(round(stop * 100))}-{int(p.qty)}"
        payload = {
            "symbol": p.symbol,
            "qty": str(int(p.qty)),
            "side": "sell",
            "type": "stop",
            "stop_price": str(round(stop, 2)),
            "time_in_force": "gtc",
            "client_order_id": cid,
        }
        try:
            r = httpx.post(f"{base}/v2/orders", json=payload, headers=_alpaca_headers(), timeout=15)
            if r.status_code == 422 and "client_order_id" in r.text:
                r = httpx.get(
                    f"{base}/v2/orders:by_client_order_id",
                    params={"client_order_id": cid},
                    headers=_alpaca_headers(),
                    timeout=15,
                )
        except Exception as exc:
            logger.warning("standing stop place failed for %s: %s", p.symbol, type(exc).__name__)
            continue
        if r.status_code not in (200, 201):
            logger.warning(
                "standing stop rejected for %s (%s): %s", p.symbol, r.status_code, r.text[:200]
            )
            continue
        oid = r.json()["id"]
        if row is None:
            row = StandingStop(
                position_id=p.id, alpaca_order_id=oid, stop_price=round(stop, 2), qty=p.qty
            )
            db.add(row)
        else:
            row.alpaca_order_id, row.stop_price = oid, round(stop, 2)
            row.qty, row.active = p.qty, True
        summary["placed"] += 1
        record_event(
            db,
            event_type="stop.standing_placed",
            summary=f"{p.symbol}: GTC stop resting at Alpaca @ {round(stop, 2)}",
            actor_type=ActorType.system,
            subject_type="position",
            subject_id=p.id,
        )
    # positions closed internally: pull their orphaned resting stops
    open_ids = {p.id for p in open_shares}
    for pid, row in rows.items():
        if row.active and pid not in open_ids:
            try:
                httpx.delete(
                    f"{base}/v2/orders/{row.alpaca_order_id}", headers=_alpaca_headers(), timeout=15
                )
            except Exception:
                pass
            row.active = False
    db.flush()
    return summary


def _broker_fills_required(order: Order) -> bool:
    """Alpaca-configured shares orders must fill AT THE BROKER: a broker
    failure rejects the order (retried next pass) rather than silently
    simulating. Simulated fills would contaminate the L2 evidence."""
    from midas.config import settings

    if not (
        settings.require_broker_fills
        and settings.alpaca_mirror_orders
        and settings.alpaca_api_key
        and settings.alpaca_api_secret
    ):
        return False
    if order.instrument == Instrument.shares:
        return True
    # options fail closed only when their mirror is on AND the account level
    # supports the structure - otherwise the simulator is the honest venue
    if settings.alpaca_mirror_options:
        _, detail = _parse_option_symbol(order.symbol)
        needed = 3 if detail.get("short_strike") is not None else 2
        level = alpaca_options_level()
        return level is not None and level >= needed
    return False


TRANSIENT_KEY = "transient_broker_failure"


def _mark_transient(order: Order) -> None:
    order.risk_check = {**(order.risk_check or {}), TRANSIENT_KEY: True}


def is_transient_rejection(order: Order) -> bool:
    """True when the order was rejected because the broker could not be
    reached or did not fill in time, and Alpaca is known to hold nothing for
    it, so a fresh plan may place it again. Risk, limit, cash, an order the
    broker refused, and unresolved orders (see is_retryable_rejection) never
    carry the flag."""
    return order.status == OrderStatus.rejected and bool(
        (order.risk_check or {}).get(TRANSIENT_KEY)
    )


UNRESOLVED_KEY = "broker_unresolved"


def _mark_unresolved(order: Order, alpaca_id: str) -> None:
    """Flag an order whose broker state is unknown. The flag (and the
    client order id Alpaca knows it by) stays on the row until a later look at
    the broker shows what became of it."""
    order.risk_check = {
        **(order.risk_check or {}),
        UNRESOLVED_KEY: True,
        "client_order_id": str(order.id),
        "alpaca_order_id": alpaca_id,
    }
    if alpaca_id:
        order.alpaca_order_id = alpaca_id


BLOCKED_KEY = "blocked_by_unresolved"


def is_blocked_by_unresolved(order: Order) -> bool:
    """Not placed because an earlier order in the symbol may still be live."""
    return order.status == OrderStatus.rejected and bool((order.risk_check or {}).get(BLOCKED_KEY))


def is_unresolved(order: Order) -> bool:
    return order.status == OrderStatus.rejected and bool(
        (order.risk_check or {}).get(UNRESOLVED_KEY)
    )


def is_retryable_rejection(order: Order) -> bool:
    """A rejection a later pass should plan again: transient, or unresolved.
    An unresolved order is safe to re-plan only because `submit` looks the
    old order up at the broker before it places anything new in that symbol."""
    return is_transient_rejection(order) or is_unresolved(order)


def _mirror_configured() -> bool:
    from midas.config import settings

    return bool(
        settings.alpaca_api_key and settings.alpaca_api_secret and settings.alpaca_mirror_orders
    )


def _book_fill(
    db: Session,
    order: Order,
    *,
    price: float,
    fee: float,
    fill_source: str,
    alpaca_id: str | None,
    requested_qty: float,
    multiplier: int = 1,
    filled_at: "datetime | None" = None,
) -> None:
    """Mark an order filled at `price` for `order.qty`, move the paper cash
    and write the audit event. `filled_at` is the broker's own time for a fill
    booked after the fact; an immediate fill is stamped now. Position booking
    stays with the caller."""
    account = get_account(db)
    notional = price * order.qty * multiplier
    order.status = OrderStatus.filled
    order.filled_price = price
    order.filled_at = filled_at or utcnow()
    cash = account["cash"] + (-notional if order.side == OrderSide.buy else notional) - fee
    set_account(db, cash=cash, equity=account["equity"])  # equity refreshed by marks
    record_event(
        db,
        event_type="order.filled",
        summary=f"{order.side.value} {order.qty:g} {order.symbol} @ {price} "
        f"({fill_source}" + (f", fees ${fee:.2f}" if fee else "") + ")",
        actor_type=ActorType.system,
        subject_type="order",
        subject_id=order.id,
        payload={
            "price": price,
            "notional": round(notional, 2),
            "fees_usd": fee,
            "fill_source": fill_source,
            "alpaca_order_id": alpaca_id,
            "requested_qty": requested_qty,
        },
    )


AUTH_ALERT_WINDOW_MINUTES = 15  # one alert per monitor pass, not per order


def _alert_auth_once(db: Session, order: Order, cause: str) -> None:
    from datetime import timedelta

    from sqlalchemy import select

    from midas.models import AuditEvent

    summary = f"Alpaca credentials rejected (401); orders are not being placed: {cause[:120]}"
    since = utcnow() - timedelta(minutes=AUTH_ALERT_WINDOW_MINUTES)
    recent = db.scalar(
        select(AuditEvent.id).where(
            AuditEvent.event_type == "ops.alert",
            AuditEvent.summary == summary,
            AuditEvent.created_at >= since,
        )
    )
    if recent is None:
        record_event(
            db,
            event_type="ops.alert",
            summary=summary,
            subject_type="order",
            subject_id=order.id,
        )


def _unresolved_orders(db: Session, symbol: str | None, exclude: uuid.UUID | None) -> list[Order]:
    from sqlalchemy import select

    query = select(Order).where(Order.status == OrderStatus.rejected)
    if symbol is not None:
        query = query.where(Order.symbol == symbol)
    if exclude is not None:
        query = query.where(Order.id != exclude)
    return [o for o in db.scalars(query.order_by(Order.created_at)) if is_unresolved(o)]


def _settle_one(db: Session, old: Order, base: str) -> str | None:
    """Ask the broker what became of one unresolved order. Filled (fully or
    partly): booked like a normal fill, at the broker's own fill time, flag
    cleared. Dead with no fill, or never seen by Alpaca: flag cleared. Still
    live: cancelled and read, bounded. Unreadable: flag kept. Returns None
    when the order is settled, else why it is not."""
    from midas.models import CORE_BOOK

    filled_at = None
    try:
        record = _lookup_order(base, str(old.id))
        fill = None
        if record is not None:
            alpaca_id = str(record["id"])
            status = record.get("status")
            if status == "filled" or status in _DEAD_STATUSES:
                fill = _fill_of(record, alpaca_id)
                filled_at = _broker_time(record.get("filled_at"))
            else:  # still live at the broker: cancel it and read the result
                fill = _cancel_and_settle(base, alpaca_id)  # filled just now
    except BrokerOrderUnresolved as exc:
        logger.warning("%s: unresolved order %s still unknown: %s", old.symbol, old.id, exc)
        return f"earlier order {old.id} is still unresolved at the broker"
    old.risk_check = {k: v for k, v in (old.risk_check or {}).items() if k != UNRESOLVED_KEY}
    if fill is None:
        record_event(
            db,
            event_type="order.unresolved_cleared",
            summary=f"{old.symbol}: earlier unresolved order {old.id} ended with no fill",
            subject_type="order",
            subject_id=old.id,
        )
        return None
    price, alpaca_id, filled_qty = fill
    requested = old.qty
    old.qty = filled_qty
    old.broker = Broker.alpaca_paper
    old.alpaca_order_id = alpaca_id
    _book_fill(
        db,
        old,
        price=price,
        fee=0.0,
        fill_source="alpaca_paper",
        alpaca_id=alpaca_id,
        requested_qty=requested,
        filled_at=filled_at,
    )
    thesis = db.get(TradeThesis, old.thesis_id)
    held = db.get(Position, old.position_id) if old.position_id else None
    if (
        old.side == OrderSide.sell
        and held is not None
        and (held.status == PositionStatus.closed or held.qty <= 1e-9)
    ):
        # the broker sold shares the ledger had already booked out another way:
        # the cash is real, so it stays booked, but the position cannot be
        # closed twice - a person has to look at which book is right
        record_event(
            db,
            event_type="ops.alert",
            summary=f"{old.symbol}: LEDGER AND BROKER DISAGREE - a late sell of {filled_qty:g} "
            f"filled at {price} but position {held.id} was already closed; the proceeds are "
            "booked, the position is not touched; check the account by hand",
            subject_type="position",
            subject_id=held.id,
        )
        return f"late sell of order {old.id} booked against an already-closed position"
    if thesis is not None:
        position = apply_fill_to_position(db, old, thesis)
        position.book = thesis.book
        # leave the thesis where a normally filled buy would: a core thesis
        # whose first buy looked unfilled was rejected (so nothing retries
        # it), and it must not stay rejected under a position that exists
        if old.side == OrderSide.buy and (
            thesis.status == ThesisStatus.approved
            or (thesis.status == ThesisStatus.rejected and thesis.book == CORE_BOOK)
        ):
            thesis.status = ThesisStatus.executed
    record_event(
        db,
        event_type="ops.alert",
        summary=f"{old.symbol}: earlier unresolved {old.side.value} {filled_qty:g} "
        f"filled at the broker after all; booked at {price}",
        subject_type="order",
        subject_id=old.id,
    )
    return f"late fill of order {old.id} booked; the plan is stale"


def _resolve_unresolved(db: Session, order: Order) -> tuple[str | None, bool]:
    """Before `order` goes out, settle the earlier unresolved order in the
    same symbol (see _settle_one). Returns None when the symbol is clear to
    trade, else why `order` must not be placed this pass (a booked late fill
    also stops it: the plan is now stale); the flag says an earlier order is
    STILL unresolved, as opposed to just settled. Only the first flagged order is
    looked at per call, which bounds the wait to RESOLVER_WORST_CASE_S; the
    others keep their flag and block the symbol."""
    if order.instrument != Instrument.shares or not _mirror_configured():
        return None, False
    from midas.config import settings

    old_orders = _unresolved_orders(db, order.symbol, order.id)
    reason: str | None = None
    for i, old in enumerate(old_orders):
        if i:
            return reason or f"earlier order {old.id} is still unresolved at the broker", True
        reason = _settle_one(db, old, settings.alpaca_paper_base_url)
    return reason, bool(old_orders) and bool(old_orders[0].risk_check.get(UNRESOLVED_KEY))


def sweep_unresolved(db: Session) -> dict[str, int]:
    """Once per monitor pass, independent of new orders: ask the broker about
    every unresolved order (at most SWEEP_MAX_ORDERS, oldest first, so the
    pass is bounded by SWEEP_MAX_ORDERS x RESOLVER_WORST_CASE_S). A fill is
    booked, a dead order cleared, an unreadable one left flagged."""
    if not _mirror_configured():
        return {"checked": 0, "settled": 0}
    from midas.config import settings

    checked = settled = 0
    flagged = _unresolved_orders(db, None, None)
    # least recently checked first, so a few unreadable orders cannot starve the rest
    flagged.sort(key=lambda o: str((o.risk_check or {}).get("last_checked_at", "")))
    for old in flagged[:SWEEP_MAX_ORDERS]:
        checked += 1
        old.risk_check = {**(old.risk_check or {}), "last_checked_at": utcnow().isoformat()}
        try:
            _settle_one(db, old, settings.alpaca_paper_base_url)
        except Exception:  # one bad order must not stop the pass or the reconciliation after it
            logger.exception("sweep of unresolved order %s failed", old.id)
            continue
        if not is_unresolved(old):
            settled += 1
    return {"checked": checked, "settled": settled}


def submit(db: Session, order: Order) -> Order:
    """Fill an order. Shares: at the Alpaca paper broker (fail-closed when
    configured). Options: internal simulator with explicit friction - fills
    through the mid plus per-contract fees, never at the frictionless mid."""
    from midas.config import settings

    blocked, still_unresolved = _resolve_unresolved(db, order)  # before ANY check
    if blocked is not None:
        order.status = OrderStatus.rejected
        order.error = f"not placed: {blocked}; will retry next pass"
        _mark_transient(order)  # nothing was sent for THIS order
        if still_unresolved:
            order.risk_check = {**order.risk_check, BLOCKED_KEY: True}
        record_event(
            db,
            event_type="order.rejected",
            summary=f"{order.symbol}: {order.error}",
            subject_type="order",
            subject_id=order.id,
        )
        return order
    price = mark_price(db, order)
    option_mid = price
    fee = 0.0
    if order.instrument == Instrument.option:
        slip = settings.option_slippage_pct / 100
        price = round(price * (1 + slip if order.side == OrderSide.buy else 1 - slip), 4)
        legs = 2 if "x" in order.symbol.rsplit("_", 1)[-1] else 1
        fee = round(settings.option_fee_per_contract * order.qty * legs, 2)
    if order.limit_price is not None and (
        (order.side == OrderSide.buy and price > order.limit_price)
        or (order.side == OrderSide.sell and price < order.limit_price)
    ):
        order.status = OrderStatus.rejected
        order.error = f"market {price} beyond limit {order.limit_price}"
        record_event(
            db,
            event_type="order.rejected",
            summary=f"{order.symbol}: {order.error}",
            subject_type="order",
            subject_id=order.id,
        )
        return order

    multiplier = 100 if order.instrument == Instrument.option else 1
    notional = price * order.qty * multiplier
    order.fees_usd = fee
    account = get_account(db)
    if order.side == OrderSide.buy and notional + fee > account["cash"]:
        order.status = OrderStatus.rejected
        order.error = f"insufficient paper cash ({account['cash']:.2f} < {notional:.2f})"
        record_event(
            db,
            event_type="order.rejected",
            summary=f"{order.symbol}: {order.error}",
            subject_type="order",
            subject_id=order.id,
        )
        return order

    # Mirror equities to the real Alpaca paper account when configured -
    # Alpaca's actual fill price becomes the ledger price and the Alpaca
    # dashboard becomes an independent record of every trade.
    fill_source = "sim"
    alpaca_id = None
    cancelled_stop: bool | None = False
    if order.side == OrderSide.sell and order.instrument == Instrument.shares and order.position_id:
        cancelled_stop = _cancel_standing_stop(db, order.position_id)
        if cancelled_stop is None:  # noqa: SIM102
            # the resting stop may still be live: selling now could fill
            # BOTH orders and go short - abort, keep the stop, alert
            order.status = OrderStatus.rejected
            order.error = (
                "standing-stop cancellation unconfirmed; exit "
                "aborted to avoid a double-sell; will retry"
            )
            _mark_transient(order)
            record_event(
                db,
                event_type="ops.alert",
                summary=f"{order.symbol}: {order.error}",
                subject_type="order",
                subject_id=order.id,
            )
            return order
    if order.instrument == Instrument.option:
        mirrored = _mirror_option_to_alpaca(order, option_mid)
    else:
        try:
            mirrored = _mirror_to_alpaca(order)
        except BrokerAuthFailed as exc:
            order.status = OrderStatus.rejected
            order.error = f"{exc}; will retry next pass"
            _mark_transient(order)
            _alert_auth_once(db, order, str(exc))
            if cancelled_stop:
                _restore_standing_stop(db, order.position_id)
            return order
        except BrokerOrderRejected as exc:
            # Alpaca refused it and holds nothing: deterministic, not retried
            order.status = OrderStatus.rejected
            order.error = str(exc)
            record_event(
                db,
                event_type="order.rejected",
                summary=f"{order.symbol}: {order.error}",
                subject_type="order",
                subject_id=order.id,
            )
            if cancelled_stop:
                _restore_standing_stop(db, order.position_id)
            return order
        except BrokerOrderUnresolved as exc:
            # the order may still be live at Alpaca. The row is flagged with
            # its client order id so that the next order in this symbol looks
            # it up first (see _resolve_unresolved) instead of trading twice.
            order.status = OrderStatus.rejected
            _mark_unresolved(order, exc.alpaca_id)
            order.error = (
                f"broker order state unresolved ({exc}); may still fill - "
                "checked against Alpaca before this symbol is traded again"
            )
            record_event(
                db,
                event_type="ops.alert",
                summary=f"{order.symbol}: {order.error}",
                subject_type="order",
                subject_id=order.id,
            )
            return order
    requested_qty = order.qty
    if mirrored is not None:
        price, alpaca_id, filled_qty = mirrored
        if abs(filled_qty - order.qty) > 1e-9:
            # the broker's fill is the fact and the planned quantity was the
            # intent: fractional shares go out rounded to Alpaca's three
            # decimals, and a ledger holding the unrounded number would
            # flag its own fill at every reconciliation
            logger.info(
                "%s: alpaca filled %g against planned %g; ledger adopts the broker's quantity",
                order.symbol,
                filled_qty,
                order.qty,
            )
            order.qty = filled_qty
        if order.instrument == Instrument.option:
            fee = 0.0  # real broker fill: no synthetic friction on top
            order.fees_usd = 0.0
        notional = price * order.qty * multiplier
        order.broker = Broker.alpaca_paper
        order.alpaca_order_id = alpaca_id
        fill_source = "alpaca_paper"
    elif _broker_fills_required(order):
        order.status = OrderStatus.rejected
        order.error = (
            "broker fill unavailable (fail-closed: simulated fills "
            "must not contaminate the broker-backed record); "
            "will retry next pass"
        )
        _mark_transient(order)
        record_event(
            db,
            event_type="order.rejected",
            summary=f"{order.symbol}: {order.error}",
            subject_type="order",
            subject_id=order.id,
        )
        if cancelled_stop:
            _restore_standing_stop(db, order.position_id)
        return order

    _book_fill(
        db,
        order,
        price=price,
        fee=fee,
        fill_source=fill_source,
        alpaca_id=alpaca_id,
        requested_qty=requested_qty,
        multiplier=multiplier,
    )
    return order


def apply_fill_to_position(db: Session, order: Order, thesis, sector: str = "") -> Position:
    """Update or create the Position for a filled order."""
    assert order.status == OrderStatus.filled and order.filled_price is not None
    position = db.get(Position, order.position_id) if order.position_id else None
    fee = order.fees_usd or 0.0
    multiplier_f = 100 if order.instrument == Instrument.option else 1
    if order.side == OrderSide.buy:
        if position is None:
            position = Position(
                thesis_id=order.thesis_id,
                ticker=thesis.ticker,
                symbol=order.symbol,
                instrument=order.instrument,
                sector=sector,
                qty=order.qty,
                avg_price=order.filled_price + fee / (order.qty * multiplier_f),
                stop_price=thesis.stop_price,
                option_detail=(
                    _parse_option_symbol(order.symbol)[1]
                    if order.instrument == Instrument.option
                    else {}
                ),
                opened_at=order.filled_at,
            )
            db.add(position)
            db.flush()
        else:
            total = position.qty + order.qty
            position.avg_price = (
                position.avg_price * position.qty
                + order.filled_price * order.qty
                + fee / multiplier_f
            ) / total
            position.qty = total
        order.position_id = position.id
        return position

    # sell: reduce/close
    if position is None:
        raise ValueError("sell order without a position")
    multiplier = 100 if order.instrument == Instrument.option else 1
    closed_qty = min(order.qty, position.qty)
    pnl = (order.filled_price - position.avg_price) * closed_qty * multiplier - fee
    position.qty -= closed_qty
    position.realized_pnl_usd += pnl
    if position.qty <= 0:
        position.status = PositionStatus.closed
        position.closed_at = order.filled_at
    record_event(
        db,
        event_type="position.reduced" if position.qty > 0 else "position.closed",
        summary=f"{position.symbol}: realized {pnl:+.2f} USD (paper)",
        subject_type="position",
        subject_id=position.id,
        payload={"pnl_usd": round(pnl, 2), "remaining_qty": position.qty},
    )
    return position


def fetch_alpaca_account() -> dict | None:
    """Alpaca's own view of the paper account (equity, cash). The
    independent set of books ours must reconcile against."""
    import httpx

    from midas.config import settings

    if not (settings.alpaca_api_key and settings.alpaca_api_secret):
        return None
    try:
        r = httpx.get(
            f"{settings.alpaca_paper_base_url}/v2/account", headers=_alpaca_headers(), timeout=15
        )
        if r.status_code == 200:
            a = r.json()
            return {"equity": float(a.get("equity") or 0), "cash": float(a.get("cash") or 0)}
    except Exception as exc:
        logger.warning("alpaca account fetch failed: %s", type(exc).__name__)
    return None


def fetch_alpaca_closed_orders() -> list[dict]:
    import httpx

    from midas.config import settings

    r = httpx.get(
        f"{settings.alpaca_paper_base_url}/v2/orders",
        params={"status": "closed", "limit": 500, "direction": "desc"},
        headers=_alpaca_headers(),
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def reconcile_mirrored_orders(db: Session, alpaca_orders: list[dict] | None = None) -> dict:
    """Execution integrity: every ledger fill that claims an Alpaca mirror
    must match Alpaca's own record (qty exact, price within a cent).
    Decisions are scored by the market; execution is scored by the broker.
    Mismatches raise loud audit events - they mean the MACHINE is wrong,
    which matters more than any single bad trade."""
    from sqlalchemy import select

    from midas.models import Broker

    ours = db.scalars(
        select(Order).where(Order.broker == Broker.alpaca_paper, Order.status == OrderStatus.filled)
    ).all()
    if not ours:
        return {"checked": 0, "matched": 0, "mismatched": 0, "unverifiable": 0}
    if alpaca_orders is None:
        try:
            alpaca_orders = fetch_alpaca_closed_orders()
        except Exception as exc:
            logger.warning("reconcile: alpaca unreachable: %s", type(exc).__name__)
            return {
                "checked": 0,
                "matched": 0,
                "mismatched": 0,
                "unverifiable": len(ours),
                "note": "alpaca unreachable",
            }
    theirs = {o.get("client_order_id"): o for o in alpaca_orders}
    matched = mismatched = unverifiable = 0
    for o in ours:
        record = theirs.get(str(o.id))
        if record is None:
            unverifiable += 1  # older than the fetch window, most likely
            continue
        their_qty = float(record.get("filled_qty") or 0)
        their_price = float(record.get("filled_avg_price") or 0)
        qty_ok = abs(their_qty - o.qty) < 1e-9
        price_ok = abs(their_price - (o.filled_price or 0)) <= 0.01
        if qty_ok and price_ok:
            matched += 1
        else:
            mismatched += 1
            record_event(
                db,
                event_type="execution.mismatch",
                summary=(
                    f"MIRROR MISMATCH {o.symbol}: ledger "
                    f"{o.qty:g}@{o.filled_price} vs alpaca "
                    f"{their_qty:g}@{their_price}"
                ),
                subject_type="order",
                subject_id=o.id,
                payload={
                    "ledger_qty": o.qty,
                    "ledger_price": o.filled_price,
                    "alpaca_qty": their_qty,
                    "alpaca_price": their_price,
                },
            )
    return {
        "checked": len(ours),
        "matched": matched,
        "mismatched": mismatched,
        "unverifiable": unverifiable,
    }


def refresh_equity(db: Session) -> float:
    """Mark open positions to market and refresh account equity."""
    account = get_account(db)
    open_pos = list(db.query(Position).filter(Position.status == PositionStatus.open))
    value = 0.0
    for p in open_pos:
        try:
            price = mark_price(db, _pseudo_order(p))
            p.last_mark_price = price
        except Exception:  # keep the last mark if the source is down
            logger.warning("mark failed for %s; using last mark", p.symbol)
            price = p.last_mark_price or p.avg_price
        multiplier = 100 if p.instrument == Instrument.option else 1
        value += price * p.qty * multiplier
    equity = account["cash"] + value
    set_account(db, cash=account["cash"], equity=equity)
    return equity


def _pseudo_order(p: Position) -> Order:
    o = Order(
        thesis_id=p.thesis_id,
        side=OrderSide.sell,
        instrument=p.instrument,
        symbol=p.symbol,
        qty=p.qty,
        reason="exit",
    )
    o.position_id = p.id
    return o
