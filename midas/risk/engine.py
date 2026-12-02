"""Risk/Sizing engine: DETERMINISTIC CODE, not a prompt.

Position size from account equity, per-trade risk cap, max total options
premium at risk, daily/weekly loss limits that HALT the pipeline, max open
positions, sector concentration. Checked at recommendation time AND again
at execution time.
"""

import math
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from midas.config import settings
from midas.models import (
    SWING_BOOK,
    Instrument,
    Position,
    PositionStatus,
    SystemState,
    ThesisStatus,
    TradeOutcome,
    TradeThesis,
    aware,
    utcnow,
)
from midas.risk import trial as swing_trial

HALT_KEY = "pipeline_halt"


@dataclass
class RiskCheck:
    ok: bool
    checks: dict[str, dict] = field(default_factory=dict)  # name -> {ok, value, limit, note}
    max_qty: float = 0.0  # shares or contracts allowed
    max_premium_usd: float = 0.0  # options only

    def to_content(self) -> dict:
        return {
            "ok": self.ok,
            "checks": self.checks,
            "max_qty": self.max_qty,
            "max_premium_usd": round(self.max_premium_usd, 2),
        }


def _check(checks: dict, name: str, ok: bool, value, limit, note: str = "") -> bool:
    checks[name] = {"ok": ok, "value": value, "limit": limit, "note": note}
    return ok


# ---------- halts ----------


def get_halt(db: Session) -> dict | None:
    row = db.get(SystemState, HALT_KEY)
    if row and row.value.get("active"):
        return row.value
    return None


def set_halt(db: Session, reason: str, until_iso: str = "") -> None:
    row = db.get(SystemState, HALT_KEY)
    value = {"active": True, "reason": reason, "until": until_iso, "set_at": utcnow().isoformat()}
    if row is None:
        db.add(SystemState(key=HALT_KEY, value=value))
    else:
        row.value = value
    db.flush()


def clear_halt(db: Session) -> None:
    row = db.get(SystemState, HALT_KEY)
    if row is not None:
        row.value = {"active": False}
        db.flush()


EQUITY_ANCHOR_KEY = "equity_anchors"


def update_equity_anchors(db: Session, equity: float) -> dict:
    """Immutable-for-the-period equity snapshots: first marked equity of
    the day and of the week. Loss halts measure marked drawdown (realized
    AND unrealized) against these."""
    now = utcnow()
    day_key = now.date().isoformat()
    week_key = (now.date() - timedelta(days=now.weekday())).isoformat()
    row = db.get(SystemState, EQUITY_ANCHOR_KEY)
    value = dict(row.value) if row else {}
    # anchor to the PRIOR session's last marked equity, not this pass's:
    # an overnight gap-down must count as today's loss, not be baked into
    # today's baseline
    carry = value.get("last_equity", equity)
    if value.get("day") != day_key:
        value.update(day=day_key, day_equity=carry)
    if value.get("week") != week_key:
        value.update(week=week_key, week_equity=carry)
    value["last_equity"] = equity
    if row is None:
        db.add(SystemState(key=EQUITY_ANCHOR_KEY, value=value))
    else:
        row.value = value
    db.flush()
    return value


def loss_limits_breached(db: Session, account_equity: float) -> str | None:
    """MARKED drawdown (realized + unrealized) vs the day/week equity
    anchors, plus the realized floor from closed-trade outcomes. Returns a
    reason string when breached."""
    anchors = (db.get(SystemState, EQUITY_ANCHOR_KEY) or SystemState(value={})).value
    if account_equity > 0:
        day_eq = anchors.get("day_equity")
        if (
            day_eq
            and settings.daily_loss_limit_pct > 0
            and (account_equity - day_eq) / day_eq * 100 <= -settings.daily_loss_limit_pct
        ):
            return (
                f"daily drawdown limit hit: marked equity {account_equity:.0f}"
                f" vs day anchor {day_eq:.0f}"
            )
        week_eq = anchors.get("week_equity")
        if (
            week_eq
            and settings.weekly_loss_limit_pct > 0
            and (account_equity - week_eq) / week_eq * 100 <= -settings.weekly_loss_limit_pct
        ):
            return (
                f"weekly drawdown limit hit: marked equity {account_equity:.0f}"
                f" vs week anchor {week_eq:.0f}"
            )
    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=day_start.weekday())
    # the realized floor guards the swing book; a core rebalance exit realises
    # months of drift at once and is covered by the marked-equity check above
    outcomes = list(
        db.scalars(
            select(TradeOutcome)
            .join(Position, Position.id == TradeOutcome.position_id)
            .where(Position.book == SWING_BOOK)
        )
    )
    day_pnl = sum(o.pnl_usd for o in outcomes if aware(o.created_at) >= day_start)
    week_pnl = sum(o.pnl_usd for o in outcomes if aware(o.created_at) >= week_start)
    if account_equity <= 0:
        return "account equity is zero or unknown"
    if (
        settings.daily_loss_limit_pct > 0
        and day_pnl < 0
        and abs(day_pnl) / account_equity * 100 >= settings.daily_loss_limit_pct
    ):
        return (
            f"daily loss limit hit: {day_pnl:.2f} USD is "
            f">= {settings.daily_loss_limit_pct}% of equity"
        )
    if (
        settings.weekly_loss_limit_pct > 0
        and week_pnl < 0
        and abs(week_pnl) / account_equity * 100 >= settings.weekly_loss_limit_pct
    ):
        return (
            f"weekly loss limit hit: {week_pnl:.2f} USD is "
            f">= {settings.weekly_loss_limit_pct}% of equity"
        )
    return None


def enforce_loss_halt(db: Session, account_equity: float) -> str | None:
    """Check loss limits; set the halt flag when breached. The halt stops
    the WHOLE pipeline until the operator clears it manually."""
    reason = loss_limits_breached(db, account_equity)
    if reason:
        set_halt(db, reason)
    return reason


# ---------- portfolio state ----------


def open_positions(db: Session, book: str | None = SWING_BOOK) -> list[Position]:
    """Open positions in one book (the swing book by default: the committee's
    caps and reviews never touch the core allocation). None = every book."""
    stmt = select(Position).where(Position.status == PositionStatus.open)
    if book is not None:
        stmt = stmt.where(Position.book == book)
    return list(db.scalars(stmt))


def open_notional_usd(db: Session) -> float:
    """Total capital tied up in open positions (shares cost + option
    premium paid)."""
    return sum(
        p.qty * p.avg_price * (100 if p.instrument == Instrument.option else 1)
        for p in open_positions(db)
    )


def open_premium_usd(db: Session) -> float:
    return sum(
        p.qty * p.avg_price * 100 for p in open_positions(db) if p.instrument == Instrument.option
    )


def regime_throttle(db: Session) -> float:
    """Risk multiplier from today's market regime. Below the 200-day the
    committee may still trade - with budgets scaled by REGIME_THROTTLE.
    The narrative ('it is just a dip') never argues with this number."""
    if not settings.regime_filter_enabled:
        return 1.0
    row = db.get(SystemState, "market_regime")
    if row is None or row.value.get("risk_on", True):
        return 1.0
    return max(0.0, min(float(settings.regime_throttle), 1.0))


def swing_budget_pct() -> float:
    """The swing book's exposure budget as a % of equity. With the core
    book on, the two books cannot both claim their full share: the swing
    budget is capped at what the core allocation leaves."""
    pct = float(settings.max_total_notional_pct)
    if settings.core_enabled:
        pct = min(pct, 100.0 - float(settings.core_allocation_pct))
    return max(pct, 0.0)


# What a swing entry leaves unspent for the price moving between sizing and
# fill. The paper broker refuses any buy whose notional passes cash, and a
# fractional entry goes to Alpaca as a MARKET order (fractional orders cannot
# carry a limit), so it can fill above the limit we sized at. Half a percent
# is wider than one session-open tick on the liquid names the screen admits
# and costs a $146 entry about 70 cents of size.
CASH_FILL_ALLOWANCE = 0.005


# Float dust, far below a cent: a quantity floored onto an exact 0.001 step
# can make quantity x price exceed the budget it was sized to by ~1e-13.
EXPOSURE_TOLERANCE_USD = 1e-6


def _floor_qty(qty: float) -> float:
    """Quantity rounded down to the three decimals Alpaca keeps (whole
    shares when fractional shares are off); the epsilon absorbs float noise
    such as 1.4999999999 for an exact 1.5."""
    if not settings.fractional_shares:
        return float(int(qty + 1e-9))
    return math.floor(qty * 1000 + 1e-6) / 1000


def spendable_cash_usd(db: Session) -> float:
    """Cash a swing entry may size against: the account's cash less the
    fill allowance. Never negative."""
    from midas.execution.paper_broker import get_account

    return max(float(get_account(db)["cash"]) * (1.0 - CASH_FILL_ALLOWANCE), 0.0)


def swing_room_usd(db: Session, account_equity: float) -> float:
    """What the swing book still has free: the smaller of the budget (less
    what is held) and the cash that exists, less one full position for every
    thesis that is approved and waiting to fill. The cycle gate, the
    committee's quoted budget read this; the executor sizes against the same
    `spendable_cash_usd`, so they cannot disagree. A committee run while this is under the smallest
    position cannot end in a trade; its risk check can only refuse."""
    budget = account_equity * swing_budget_pct() / 100.0
    slot = account_equity * float(settings.max_notional_pct_per_trade) / 100.0
    waiting = len(
        list(
            db.scalars(
                select(TradeThesis).where(
                    TradeThesis.status == ThesisStatus.approved,
                    TradeThesis.book == SWING_BOOK,
                )
            )
        )
    )
    free = min(budget - open_notional_usd(db), spendable_cash_usd(db))
    return free - waiting * slot


# ---------- sizing ----------


def check_shares_trade(
    db: Session,
    *,
    account_equity: float,
    entry_price: float,
    stop_price: float,
    sector: str = "",
    first_target: float | None = None,
    risk_scale: float = 1.0,
    spendable_cash: float | None = None,
) -> RiskCheck:
    """Size a stock position: risk (entry-stop) per share against the
    per-trade risk cap; then portfolio-level caps. With a first target the
    reward-to-risk floor is checked too (the committee's provisional sizing
    has none; the executor passes the thesis's). `risk_scale` below 1
    shrinks the risk budget: an earnings play inside the entry window is
    sized at half. `spendable_cash` caps the notional at cash that exists
    (see `spendable_cash_usd`); None leaves the size to the rules alone."""
    checks: dict[str, dict] = {}
    ok = True

    halt = get_halt(db)
    ok &= _check(
        checks,
        "pipeline_not_halted",
        halt is None,
        halt["reason"] if halt else "none",
        "no active halt",
    )
    risk_per_share = entry_price - stop_price
    ok &= _check(
        checks,
        "stop_below_entry",
        risk_per_share > 0,
        round(risk_per_share, 4),
        "> 0",
        "long-only book: stop must be below entry",
    )
    floor = float(settings.min_reward_to_risk)
    if first_target is not None and floor > 0 and risk_per_share > 0:
        rr = (float(first_target) - entry_price) / risk_per_share
        ok &= _check(
            checks,
            "reward_to_risk",
            rr >= floor,
            f"{rr:.2f}:1",
            f">= {floor:g}:1",
            "first target vs stop distance; a thin trade is not evidence",
        )
    ok &= _check(checks, "positive_equity", account_equity > 0, account_equity, "> 0")
    ok = bool(ok) and ok  # normalize
    throttle = regime_throttle(db)
    if throttle <= 0:
        ok = _check(
            checks, "regime", False, "risk-off (throttle 0)", "SPY above 200d, or throttle > 0"
        )
    elif throttle < 1:
        _check(checks, "regime_throttle", True, f"x{throttle}", "risk-off: budgets scaled down")
    max_qty = 0.0
    if ok and risk_per_share > 0:
        scale = max(0.0, min(float(risk_scale), 1.0))
        risk_budget = account_equity * settings.per_trade_risk_pct / 100 * throttle * scale
        max_qty = (
            round(risk_budget / risk_per_share, 3)
            if settings.fractional_shares
            else int(risk_budget / risk_per_share)
        )
        _check(
            checks,
            "per_trade_risk",
            True,
            (
                f"{settings.per_trade_risk_pct}% -> {max_qty} shares"
                if scale == 1.0
                else f"{settings.per_trade_risk_pct}% x {scale:g} -> {max_qty} shares"
            ),
            f"{settings.per_trade_risk_pct}% of equity",
            "" if scale == 1.0 else "half size: earnings inside the entry window",
        )
        # notional cap: a tight stop must not concentrate the whole account
        # into one name (gap risk ignores stops)
        raw_cap = (
            account_equity
            * settings.max_notional_pct_per_trade
            / 100
            * throttle
            * scale  # half size is half the position, not half a risk budget
            / max(entry_price, 0.01)
        )
        # round DOWN (as the cash cap does): rounding to nearest could put the
        # notional a few cents past the budget and fail total_exposure
        notional_cap_qty = _floor_qty(raw_cap)
        if notional_cap_qty < max_qty:
            max_qty = notional_cap_qty
            _check(
                checks,
                "notional_cap",
                True,
                f"capped to {max_qty} shares",
                (
                    f"<= {settings.max_notional_pct_per_trade}% of equity notional"
                    if scale == 1.0
                    else f"<= {settings.max_notional_pct_per_trade}% x {scale:g} of equity notional"
                ),
            )
        if spendable_cash is not None:
            # round DOWN to the three decimals Alpaca keeps, so qty x entry
            # (the limit the order carries) cannot pass the cash
            cash_qty = _floor_qty(spendable_cash / max(entry_price, 0.01))
            if cash_qty < max_qty:
                max_qty = cash_qty
                _check(
                    checks,
                    "cash_cap",
                    True,
                    f"capped to {max_qty} shares (${max_qty * entry_price:,.2f})",
                    f"<= ${spendable_cash:,.2f} spendable cash",
                    "cash less the fill allowance; a size under the floor is skipped",
                )
        if max_qty <= 0:
            ok = _check(
                checks, "size_nonzero", False, 0, "> 0 shares", "stop too far for the risk budget"
            )
        else:
            # a fraction of a share is a real position; dust is not
            floor = float(settings.min_swing_notional_usd)
            notional = max_qty * entry_price
            if floor > 0:
                ok &= _check(
                    checks,
                    "min_notional",
                    notional >= floor,
                    f"${notional:,.2f}",
                    f">= ${floor:,.0f}",
                    "a position below the floor is dust, not evidence",
                )
    ok &= _portfolio_checks(
        db, checks, sector, account_equity=account_equity, new_notional=max_qty * entry_price
    )
    return RiskCheck(ok=bool(ok), checks=checks, max_qty=max_qty)


def check_option_trade(
    db: Session,
    *,
    account_equity: float,
    premium_per_contract: float,
    dte: int,
    sector: str = "",
    risk_scale: float = 1.0,
) -> RiskCheck:
    """Size an options position. Defined-risk: max loss = premium, so the
    premium itself is the risk and must fit ALL premium caps. `risk_scale`
    below 1 shrinks the per-trade premium cap (an earnings play inside the
    entry window is sized at half)."""
    checks: dict[str, dict] = {}
    ok = True

    halt = get_halt(db)
    ok &= _check(
        checks,
        "pipeline_not_halted",
        halt is None,
        halt["reason"] if halt else "none",
        "no active halt",
    )
    ok &= _check(
        checks,
        "min_dte",
        dte >= settings.min_dte_at_entry,
        dte,
        f">= {settings.min_dte_at_entry}",
        "swing options only; no short-dated gamma",
    )
    ok &= _check(checks, "positive_equity", account_equity > 0, account_equity, "> 0")
    ok &= _check(checks, "premium_positive", premium_per_contract > 0, premium_per_contract, "> 0")

    max_contracts = 0
    max_premium = 0.0
    throttle = regime_throttle(db)
    if throttle <= 0:
        ok = _check(
            checks, "regime", False, "risk-off (throttle 0)", "SPY above 200d, or throttle > 0"
        )
    elif throttle < 1:
        _check(checks, "regime_throttle", True, f"x{throttle}", "risk-off: budgets scaled down")
    if ok:
        scale = max(0.0, min(float(risk_scale), 1.0))
        per_trade_cap = (
            account_equity
            * min(settings.per_trade_risk_pct, settings.max_premium_pct_per_trade)
            / 100
            * throttle
            * scale
        )
        total_cap = account_equity * settings.max_total_premium_pct / 100 * throttle
        already_open = open_premium_usd(db)
        room = max(total_cap - already_open, 0.0)
        max_premium = min(per_trade_cap, room)
        cost_per_contract = premium_per_contract * 100
        max_contracts = int(max_premium / cost_per_contract)
        _check(
            checks,
            "premium_caps",
            max_contracts >= 1,
            f"cap ${max_premium:.0f} / contract ${cost_per_contract:.0f} "
            f"-> {max_contracts} contract(s)",
            f"min({settings.per_trade_risk_pct}%, {settings.max_premium_pct_per_trade}%) "
            f"per trade; {settings.max_total_premium_pct}% total premium",
            "" if scale == 1.0 else "half size: earnings inside the entry window",
        )
        if max_contracts < 1:
            ok = False
    ok &= _portfolio_checks(
        db,
        checks,
        sector,
        account_equity=account_equity,
        new_notional=max_contracts * premium_per_contract * 100,
    )
    return RiskCheck(ok=bool(ok), checks=checks, max_qty=max_contracts, max_premium_usd=max_premium)


def _portfolio_checks(
    db: Session, checks: dict, sector: str, account_equity: float = 0.0, new_notional: float = 0.0
) -> bool:
    ok = True
    trial = swing_trial.status(db)
    if trial.active and trial.closed:
        ok &= _check(
            checks,
            "swing_trial",
            not trial.ended,
            trial.value(),
            f"average above zero after {trial.needed} closed trades",
            "the stop rule written before the trial began",
        )
    positions = open_positions(db)
    ok &= _check(
        checks,
        "max_open_positions",
        len(positions) < settings.max_open_positions,
        len(positions),
        f"< {settings.max_open_positions}",
    )
    if account_equity > 0 and new_notional > 0:
        deployed = open_notional_usd(db)
        budget_pct = swing_budget_pct()
        budget = account_equity * budget_pct / 100
        ok &= _check(
            checks,
            "total_exposure",
            deployed + new_notional <= budget + EXPOSURE_TOLERANCE_USD,
            f"${deployed:,.0f} open + ${new_notional:,.0f} new",
            f"<= {budget_pct:g}% of equity (${budget:,.0f})",
        )
    # sector fail-closed: unknown classification is a bucket with the same
    # caps, never a bypass
    label = sector or "UNKNOWN"
    in_sector = [p for p in positions if (p.sector or "UNKNOWN") == label]
    ok &= _check(
        checks,
        "sector_concentration",
        len(in_sector) < settings.max_positions_per_sector,
        f"{len(in_sector)} in {label}",
        f"< {settings.max_positions_per_sector} per sector",
    )
    if account_equity > 0 and new_notional > 0:
        sec_notional = sum(
            p.qty * p.avg_price * (100 if p.instrument == Instrument.option else 1)
            for p in in_sector
        )
        sec_budget = account_equity * settings.max_sector_notional_pct / 100
        ok &= _check(
            checks,
            "sector_notional",
            sec_notional + new_notional <= sec_budget,
            f"${sec_notional:,.0f} in {label} + ${new_notional:,.0f} new",
            f"<= {settings.max_sector_notional_pct}% of equity",
        )
    return bool(ok)
