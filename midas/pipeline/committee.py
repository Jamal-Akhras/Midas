"""The per-ticker committee pipeline:

screen context (code: today's screener record + technical block) ->
fundamentals + catalysts (cheap) -> passable gate (deterministic filter +
cheap-model triage) -> deep research (expensive, gate-passers only) ->
bull & bear (different models) -> options
structurer (code checks + LLM assist + code re-validation) -> risk engine
(code) -> Investor Agent verdict -> thesis + approval gate.

Every LLM stage is told the book and the horizon first (a long-only swing
book, 5-N day holds): without that, the committee judged pullback setups on
long-run valuation and refused 4/4 candidates (2026-11-09/10).

Commit-per-stage: a crash loses at most the stage in flight; re-running the
same run resumes past completed artifacts.
"""

import json
import logging
import uuid
from collections.abc import Callable
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from midas.agents.defs import AGENT_DEFS
from midas.audit import record_event
from midas.config import settings
from midas.models import (
    SWING_BOOK,
    ActorType,
    ApprovalRequest,
    ArtifactType,
    Direction,
    Instrument,
    OptionStrategy,
    OptionStructure,
    OptionType,
    PipelineRun,
    Position,
    PositionStatus,
    ResearchArtifact,
    RunKind,
    RunStatus,
    ThesisStatus,
    TradeThesis,
    aware,
    utcnow,
)
from midas.pipeline import earnings
from midas.pipeline.earnings import parse_date as parse_earnings_date
from midas.pipeline.runner import (
    check_daily_spend,
    existing_artifact,
    required_artifact,
    run_agent_stage,
    stage_provider,
    store_code_artifact,
)
from midas.pipeline.setup_gate import setup_gate
from midas.providers.router import ModelRouter
from midas.risk import engine as risk_engine
from midas.risk import structurer_checks, verdict_checks
from midas.tools.base import ToolContext
from midas.tools.registry import TOOLS

logger = logging.getLogger(__name__)

MIN_TECHNICAL_BARS = 20
CONTEXT_BARS = 60


def horizon_text() -> str:
    """The sentence every LLM stage reads first: which book, how long a
    position lives, where the stop sits. Read by fundamentals through the
    investor so no stage judges a 3-week trade as a 3-year investment."""
    days = settings.max_holding_days if settings.max_holding_days > 0 else 21
    return (
        "Research this candidate for a SWING trade in a long-only book: entries are "
        f"held 5-{days} days with a stop 2-25% below entry."
    )


def _task(text: str) -> str:
    return f"{horizon_text()}\n\n{text}"


ATR_BARS = 14
GAP_LOOKBACK_BARS = 30
GAP_MIN_PCT = 3.0
GAP_MIN_VOLUME_RATIO = 1.5
RS_BARS = 20


def _last_gap(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    vols: list[float],
    dates: list[str],
) -> dict | None:
    """The most recent open at least `GAP_MIN_PCT` from the prior close on
    `GAP_MIN_VOLUME_RATIO` times the volume of the 20 bars before it,
    inside `GAP_LOOKBACK_BARS`; whether the last close still holds that
    bar's low (up gap) or high (down gap). An event day as the tape shows
    it, which is what "post-earnings" has to mean when no one has the date."""
    n = len(closes)
    for i in range(n - 1, max(0, n - GAP_LOOKBACK_BARS) - 1, -1):
        if i < 1:
            break
        prev_vols = vols[max(0, i - 20) : i]
        avg = sum(prev_vols) / len(prev_vols) if prev_vols else 0.0
        if closes[i - 1] <= 0 or avg <= 0:
            continue
        gap = (opens[i] / closes[i - 1] - 1) * 100
        ratio = vols[i] / avg
        if abs(gap) < GAP_MIN_PCT or ratio < GAP_MIN_VOLUME_RATIO:
            continue
        up = gap > 0
        out = {
            "date": dates[i],
            "gap_pct": round(gap, 1),
            "volume_ratio": round(ratio, 1),
            "sessions_ago": n - 1 - i,
            "direction": "up" if up else "down",
        }
        if up:
            out["low"] = lows[i]
            out["holds"] = closes[-1] >= lows[i]
        else:
            out["high"] = highs[i]
            out["holds"] = closes[-1] <= highs[i]
        return out
    return None


EARNINGS_GAP_DAYS = 3  # a gap this soon after a report is the report's


def technical_block(
    bars: list[dict],
    today: date | None = None,
    benchmark_bars: list[dict] | None = None,
    earnings: dict | None = None,
) -> dict | None:
    """Deterministic technical state from COMPLETED daily bars (today's
    partial session is dropped). None when there is too little history.
    The investor once called AAPL "extended" at +1.5% vs its 10-day mean;
    these numbers replace that impression. Since 2026-11-13 the block also
    carries the structure a setup is made of - the 20-day high and the
    swing low since it, the 14-day ATR, the last volume gap, whether the
    last close reclaimed the 10-day mean and the prior close, relative
    strength against `benchmark_bars` - and names the setup itself.
    `earnings` is the calendar tool's record (last/next report dates): the
    block carries both as days, and a gap inside `EARNINGS_GAP_DAYS` of the
    last report is the report's."""
    from midas.pipeline.setup_gate import code_setup, structure_levels

    today = today or date.today()
    last_report = parse_earnings_date((earnings or {}).get("last_report_date"))
    next_report = parse_earnings_date((earnings or {}).get("next_report_date"))
    cutoff = today.isoformat()
    done = [b for b in bars if str(b.get("date", "")) < cutoff]
    if len(done) < MIN_TECHNICAL_BARS:
        return None
    closes = [float(b["close"]) for b in done]
    highs = [float(b.get("high") or b["close"]) for b in done]
    lows = [float(b.get("low") or b["close"]) for b in done]
    opens = [float(b.get("open") or b["close"]) for b in done]
    vols = [float(b.get("volume") or 0) for b in done]
    dates = [str(b.get("date", "")) for b in done]
    c = closes[-1]
    ma10 = round(sum(closes[-10:]) / 10, 4)
    ma20 = round(sum(closes[-20:]) / 20, 4)
    ma50 = round(sum(closes[-50:]) / 50, 4) if len(closes) >= 50 else None
    n = len(done)
    hi_idx = max(range(n - 20, n), key=lambda i: (highs[i], i))
    high20 = highs[hi_idx]
    lo_idx = min(range(hi_idx, n), key=lambda i: (lows[i], -i))
    v5 = sum(vols[-5:]) / 5
    v20 = sum(vols[-20:]) / 20
    trs = [
        max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        for i in range(max(1, n - ATR_BARS), n)
    ]
    atr = round(sum(trs) / len(trs), 4) if len(trs) >= ATR_BARS else None
    if ma50 is not None:
        trend = "uptrend" if c > ma50 and ma20 > ma50 else "downtrend" if c < ma50 else "mixed"
    else:
        trend = "uptrend" if c > ma20 and ma10 > ma20 else "mixed"
    rs = None
    if benchmark_bars:
        bench = [float(b["close"]) for b in benchmark_bars if str(b.get("date", "")) < cutoff]
        if len(bench) > RS_BARS and n > RS_BARS and bench[-RS_BARS - 1] > 0:
            own = c / closes[-RS_BARS - 1] - 1
            idx = bench[-1] / bench[-RS_BARS - 1] - 1
            rs = round((own - idx) * 100, 2)
    gap = _last_gap(opens, highs, lows, closes, vols, dates)
    if gap is not None:
        gap["earnings"] = False
        if last_report is not None:
            try:
                since = (date.fromisoformat(gap["date"]) - last_report).days
            except ValueError:
                since = -1
            gap["earnings"] = 0 <= since <= EARNINGS_GAP_DAYS
    block = {
        "as_of": dates[-1],
        "bars_used": n,
        "close": c,
        "ma10": ma10,
        "ma20": ma20,
        "ma50": ma50,
        "extension_vs_10d_pct": round((c / ma10 - 1) * 100, 2),
        "pullback_from_20d_high_pct": round((1 - c / high20) * 100, 2),
        "change_5d_pct": round((c / closes[-6] - 1) * 100, 2),
        "volume_5d_over_20d": round(v5 / v20, 2) if v20 else None,
        "above_ma50": (c > ma50) if ma50 is not None else None,
        "trend": trend,
        "high_20d": {"price": high20, "date": dates[hi_idx]},
        "swing_low": {"price": lows[lo_idx], "date": dates[lo_idx]},
        "atr14": atr,
        "atr14_pct": round(atr / c * 100, 2) if atr is not None and c else None,
        "prior_close": closes[-2],
        "prior_high": highs[-2],
        "reclaim": c > ma10 and c > closes[-2],
        "reclaim_bar": c > highs[-2],
        "last_gap": gap,
        "rs_20d_vs_spy_pct": rs,
        "last_earnings_date": last_report.isoformat() if last_report else None,
        "days_since_earnings": (today - last_report).days if last_report else None,
        "next_earnings_date": next_report.isoformat() if next_report else None,
        "days_to_earnings": (next_report - today).days if next_report else None,
    }
    block["setup"], block["setup_note"] = code_setup(block)
    block["levels"] = structure_levels(block)
    return block


def todays_screen_record(db: Session, ticker: str, today: date | None = None) -> dict | None:
    """The screener's own record for this ticker from today's latest screen
    (setup, score, rationale, price), or None for a manual run / a ticker
    that was not on today's screen."""
    today = today or utcnow().date()
    art = db.scalar(
        select(ResearchArtifact)
        .where(ResearchArtifact.artifact_type == ArtifactType.screen_results)
        .order_by(ResearchArtifact.created_at.desc())
    )
    if art is None or aware(art.created_at).date() != today:
        return None
    for cand in art.content.get("candidates") or []:
        if str(cand.get("ticker", "")).upper() == ticker.upper():
            return {
                "setup": cand.get("setup", ""),
                "score": cand.get("score"),
                "rationale": cand.get("rationale", ""),
                "data_points": cand.get("data_points") or [],
                "price_at_screen": cand.get("price"),
                "screened_at": aware(art.created_at).isoformat(),
            }
    return None


RECENT_EXIT_DAYS = 10


def recent_exit(db: Session, ticker: str, days: int = RECENT_EXIT_DAYS) -> dict | None:
    """The last swing exit in this ticker inside `days`, as the committee
    should see it before re-entering: when, at what price, how it ended and
    why. A stopped-out name stays eligible for the screen; a committee that
    buys the bounce must at least know it is buying the bounce."""
    from midas.models import AuditEvent, Order, OrderSide, OrderStatus, TradeOutcome

    since = utcnow() - timedelta(days=days)
    p = db.scalar(
        select(Position)
        .where(
            Position.ticker == ticker.upper(),
            Position.book == SWING_BOOK,
            Position.status == PositionStatus.closed,
            Position.closed_at.is_not(None),
        )
        .order_by(Position.closed_at.desc())
    )
    if p is None or p.closed_at is None or aware(p.closed_at) < since:
        return None
    sell = db.scalar(
        select(Order)
        .where(
            Order.position_id == p.id,
            Order.side == OrderSide.sell,
            Order.status == OrderStatus.filled,
        )
        .order_by(Order.created_at.desc())
    )
    outcome = db.scalar(select(TradeOutcome).where(TradeOutcome.position_id == p.id))
    exit_price = float(sell.filled_price) if sell is not None and sell.filled_price else None
    if outcome is not None:
        pnl_pct: float | None = round(float(outcome.pnl_pct), 2)
        exit_kind = str(outcome.exit_kind)
    else:
        pnl_pct = (
            round((exit_price / p.avg_price - 1) * 100, 2) if exit_price and p.avg_price else None
        )
        exit_kind = "unknown"
    why = db.scalar(
        select(AuditEvent)
        .where(
            AuditEvent.subject_id == p.id,
            AuditEvent.event_type.in_(
                ["stop.breach_exit", "stop.time", "portfolio.action", "position.reviewed"]
            ),
        )
        .order_by(AuditEvent.created_at.desc())
    )
    return {
        "closed_at": str(p.closed_at),
        "days_ago": (utcnow() - aware(p.closed_at)).days,
        "entry": p.avg_price,
        "exit_price": exit_price,
        "pnl_pct": pnl_pct,
        "exit_kind": exit_kind,
        "reason": why.summary if why is not None else "",
    }


def recent_exit_note(exit_: dict | None) -> str:
    if exit_ is None:
        return f"no swing exit in this ticker in the last {RECENT_EXIT_DAYS} days"
    kind = {"stop": "stopped out", "time": "time-stopped", "target": "took profit"}.get(
        str(exit_["exit_kind"]), f"exited ({exit_['exit_kind']})"
    )
    price = f" at {exit_['exit_price']:g}" if exit_.get("exit_price") else ""
    pnl = f" ({exit_['pnl_pct']:+.1f}%)" if exit_.get("pnl_pct") is not None else ""
    why = f": {exit_['reason']}" if exit_.get("reason") else ""
    return (
        f"RECENT EXIT: {kind} {exit_['days_ago']} day(s) ago{price}{pnl} after entering at "
        f"{exit_['entry']:g}{why}. A re-entry needs a reason the last exit did not have; "
        "the same setup label a day later is not one."
    )


def screen_context_content(
    db: Session,
    ticker: str,
    bars: list[dict],
    bars_error: str = "",
    benchmark_bars: list[dict] | None = None,
    earnings_dates: dict | None = None,
) -> dict:
    """The `screen_context` artifact: what the screen saw plus the technical
    block. Fenced into triage, bull, bear and the investor."""
    screen = todays_screen_record(db, ticker)
    tech = (
        technical_block(bars, benchmark_bars=benchmark_bars, earnings=earnings_dates)
        if bars
        else None
    )
    exit_ = recent_exit(db, ticker)
    if screen is None:
        screen_note = (
            "no screen record for today (manual run, or the ticker was not on today's "
            "screen); judge the setup from the technical block"
        )
    else:
        screen_note = (
            f"today's screen listed {ticker} as '{screen['setup']}' (score "
            f"{screen['score']}); judge the trade against THIS setup"
        )
    if tech is None:
        technical_note = bars_error or (
            f"fewer than {MIN_TECHNICAL_BARS} completed daily bars; technical state unknown"
        )
    else:
        technical_note = (
            "computed in code from completed daily bars (today's partial session "
            "excluded): extension is vs the 10-day mean, pullback is from the 20-day high, "
            "volume_5d_over_20d < 1 means volume contracted into the pullback; `setup` is "
            "the code's own label (see setup_note), `swing_low` is the lowest low since the "
            "20-day high (the structural stop goes under it), `high_20d` is the first "
            "target's reference, `atr14` is one day's range (a stop inside it is noise), "
            "`reclaim` is a close back above the 10-day mean and the prior close; `levels` "
            "are the code's own stop (under the swing low or the gap bar's low, never "
            "nearer than the minimum ATR distance), first target (the 20-day high, when one "
            "is overhead) and the reward-to-risk between them from the last close - the "
            "verdict's levels are checked against the same arithmetic"
        )
    failures = setup_gate(tech, str((screen or {}).get("setup") or "")) if tech else []
    if tech is None:
        gate_note = "setup gate: not evaluated (technical state unknown)"
    elif failures:
        gate_note = (
            "SETUP GATE: FAILED - "
            + "; ".join(failures)
            + ". No swing setup describes this chart; a trade verdict here needs a "
            "reason the gate cannot see."
        )
    else:
        gate_note = "setup gate: passed (no structural objection to the setup)"
    return {
        "ticker": ticker,
        "screen": screen,
        "screen_note": screen_note,
        "technical": tech,
        "technical_note": technical_note,
        "gate": {"passed": not failures, "failures": failures, "evaluated": tech is not None},
        "gate_note": gate_note,
        "recent_exit": exit_,
        "recent_exit_note": recent_exit_note(exit_),
        "deterministic": True,
    }


EVIDENCE_SOURCES = (
    "screen_context",
    "screen context",
    "technical",
    "fundamentals",
    "dossier",
    "catalyst",
    "filing",
    "10-k",
    "10-q",
    "8-k",
    "form 4",
    "insider tool",
    "earnings data",
)


def evidence_audit(items: list) -> dict:
    """How many of a case's key_evidence items name the artifact they came
    from. Code cannot check a claim; it can check whether the claim says
    where it is from, and an item that does not is opinion (NVDA's bull,
    bear and verdict cited nothing, 2026-11-11)."""
    texts = [str(x) for x in (items or [])]
    unsourced = [t for t in texts if not any(s in t.lower() for s in EVIDENCE_SOURCES)]
    return {"total": len(texts), "sourced": len(texts) - len(unsourced), "unsourced": unsourced}


def evidence_note(bull: dict, bear: dict) -> str:
    def _side(name: str, a: dict) -> str:
        line = f"{name} {a['sourced']}/{a['total']} items name an artifact"
        if a["unsourced"]:
            line += " (unsourced: " + "; ".join(str(u)[:80] for u in a["unsourced"][:3]) + ")"
        return line

    return (
        f"EVIDENCE AUDIT: {_side('bull', bull)}; {_side('bear', bear)}. "
        "Unsourced items are opinion and carry no weight."
    )


def conviction_comparison(bull: float, bear: float) -> str:
    """The risk check's one-line account of the bull and bear convictions.
    A tie is reported as a tie: telling the investor the bull "won" a 7-7
    nudged a long-only book toward entering (NVDA, 2026-11-11)."""
    if bull == bear:
        return (
            f"bull and bear tied at {bull:.1f} - the tie is yours to break on the "
            "evidence (structure outranks opinion), not on the sizing"
        )
    if bull > bear:
        return f"bull case won the conviction comparison ({bull:.1f} vs {bear:.1f})"
    return f"bear case won the conviction comparison ({bear:.1f} vs {bull:.1f})"


class CommitteeResult:
    def __init__(
        self,
        run_id: uuid.UUID,
        status: RunStatus,
        note: str = "",
        thesis_id: uuid.UUID | None = None,
    ):
        self.run_id = run_id
        self.status = status
        self.note = note
        self.thesis_id = thesis_id

    def __repr__(self) -> str:
        return f"CommitteeResult({self.status.value}: {self.note})"


def run_committee(
    session_factory: Callable[[], Session],
    router: ModelRouter,
    ticker: str,
    *,
    resume_run_id: uuid.UUID | None = None,
) -> CommitteeResult:
    ticker = ticker.upper()

    with session_factory() as db:
        halt = risk_engine.get_halt(db)
        if halt:
            raise RuntimeError(f"pipeline halted: {halt['reason']}")
        check_daily_spend(db)
        if resume_run_id is not None:
            run = db.get(PipelineRun, resume_run_id)
            if run is None or run.ticker != ticker:
                raise ValueError("resume_run_id does not match a run for this ticker")
            run.status = RunStatus.running
            run.error = ""
        else:
            run = PipelineRun(kind=RunKind.committee, ticker=ticker)
            db.add(run)
            db.flush()
            record_event(
                db,
                event_type="run.created",
                summary=f"Committee run created for {ticker}",
                actor_type=ActorType.operator,
                run_id=run.id,
            )
        db.commit()
        run_id = run.id

    try:
        return _run_stages(session_factory, router, ticker, run_id)
    except Exception as exc:
        logger.exception("committee run %s failed", run_id)
        with session_factory() as db:
            run = db.get(PipelineRun, run_id)
            if run is not None and run.status == RunStatus.running:
                # Client-visible error carries the exception class only;
                # provider/tool exception text can carry keys and internals.
                run.status = RunStatus.failed
                run.error = f"stage '{run.stage}' failed ({type(exc).__name__}): {str(exc)[:800]}"
                record_event(db, event_type="run.failed", summary=run.error, run_id=run_id)
                db.commit()
        raise


def _done(
    db: Session,
    run: PipelineRun,
    note: str,
    thesis_id: uuid.UUID | None = None,
    status: RunStatus = RunStatus.done,
) -> CommitteeResult:
    run.status = status
    record_event(db, event_type="run.completed", summary=f"{run.ticker}: {note}", run_id=run.id)
    db.commit()
    return CommitteeResult(run.id, status, note, thesis_id)


def _run_stages(session_factory, router, ticker: str, run_id) -> CommitteeResult:
    # ---- deterministic pre-gate: quote floors ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        ctx = ToolContext(db, run_id=run_id, ticker=ticker)
        execute = ctx.executor(TOOLS)
        quote = execute("get_quote", {"ticker": ticker})["data"]
        sector = quote.get("sector", "")
        spot = float(quote["price"])
        floors_ok = (
            spot >= settings.min_price_usd
            and float(quote.get("avg_volume") or 0) >= settings.min_avg_daily_volume
        )
        if not floors_ok:
            art = store_code_artifact(
                db,
                run,
                agent_slug="gate",
                artifact_type=ArtifactType.triage,
                ticker=ticker,
                content={
                    "ticker": ticker,
                    "passable": False,
                    "reasons": [f"price ${spot} or volume below floors"],
                    "data_quality_flags": [],
                    "deterministic": True,
                },
            )
            ctx.stamp_artifact(art.id)
            return _done(db, run, "not passable (deterministic floors)")
        db.commit()

    # ---- setup context (code, $0): today's screen record + technical block ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        if existing_artifact(db, run_id, ArtifactType.screen_context) is None:
            ctx = ToolContext(db, run_id=run_id, ticker=ticker)
            execute = ctx.executor(TOOLS)
            bars: list[dict] = []
            bars_error = ""
            bench: list[dict] | None = None
            try:
                bars = execute("get_daily_bars", {"ticker": ticker, "days": CONTEXT_BARS})["data"]
            except Exception as exc:  # noqa: BLE001 - context is best-effort; the run goes on
                bars_error = (
                    f"daily bars unavailable ({type(exc).__name__}); technical state unknown"
                )
                logger.warning("screen context bars failed for %s: %s", ticker, exc)
            if bars:
                try:
                    bench = execute("get_daily_bars", {"ticker": "SPY", "days": CONTEXT_BARS})[
                        "data"
                    ]
                except Exception as exc:  # noqa: BLE001 - relative strength is a nicety
                    logger.warning("screen context SPY bars failed: %s", type(exc).__name__)
            edates: dict | None = None
            try:
                edates = execute("get_earnings_dates", {"ticker": ticker})["data"]
            except Exception as exc:  # noqa: BLE001 - an unknown date is a missing fact
                logger.warning("screen context earnings dates failed: %s", type(exc).__name__)
            art = store_code_artifact(
                db,
                run,
                agent_slug="screen-context",
                artifact_type=ArtifactType.screen_context,
                ticker=ticker,
                content=screen_context_content(db, ticker, bars or [], bars_error, bench, edates),
            )
            ctx.stamp_artifact(art.id)
        db.commit()

    # ---- cheap research stages (the passable gate reads these) ----
    for slug in ("fundamentals", "catalyst"):
        with session_factory() as db:
            run = db.get(PipelineRun, run_id)
            run_agent_stage(
                db,
                router,
                run,
                AGENT_DEFS[slug],
                task_text=horizon_text(),
                ticker=ticker,
            )
            db.commit()

    # ---- passable gate: cheap-model triage ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        _, triage = run_agent_stage(
            db,
            router,
            run,
            AGENT_DEFS["triage"],
            task_text=_task("Is this ticker passable for full committee treatment?"),
            ticker=ticker,
        )
        if not triage.passable:
            return _done(db, run, f"not passable: {'; '.join(triage.reasons)}")
        db.commit()

    # ---- deep research: the expensive stage runs ONLY on gate-passers ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        run_agent_stage(
            db,
            router,
            run,
            AGENT_DEFS["deep-research"],
            task_text=horizon_text(),
            ticker=ticker,
        )
        db.commit()

    # ---- bull and bear, independently, different models ----
    for slug in ("bull", "bear"):
        with session_factory() as db:
            run = db.get(PipelineRun, run_id)
            run_agent_stage(
                db,
                router,
                run,
                AGENT_DEFS[slug],
                task_text=_task("Build your strongest honest case from the committee documents."),
                ticker=ticker,
            )
            db.commit()

    # ---- the two cases must actually have come from different providers ----
    with session_factory() as db:
        run = db.get_one(PipelineRun, run_id)
        bull_provider = stage_provider(db, router, run_id, "bull")
        bear_provider = stage_provider(db, router, run_id, "bear")
        if bull_provider is not None and bull_provider == bear_provider:
            # Recorded either way: a single-provider debate must never read as a
            # two-model one in the ledger. The gate decides only whether to stop.
            refused = settings.require_case_provider_diversity
            verdict_note = (
                "one model arguing with itself is not a committee; run refused"
                if refused
                else "noted, not refused (REQUIRE_CASE_PROVIDER_DIVERSITY=false)"
            )
            record_event(
                db,
                event_type="committee.provider_collision",
                summary=f"{ticker}: bull and bear both ran on '{bull_provider}' - {verdict_note}",
                run_id=run_id,
                payload={"bull": bull_provider, "bear": bear_provider, "refused": refused},
            )
            if refused:
                return _done(
                    db,
                    run,
                    f"refused: bull and bear both produced by '{bull_provider}' "
                    "(REQUIRE_CASE_PROVIDER_DIVERSITY)",
                    status=RunStatus.failed,
                )
        db.commit()

    # ---- options structurer: code candidates -> LLM assist -> code re-validation ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        bull = required_artifact(db, run_id, ArtifactType.bull_case).content
        bear = required_artifact(db, run_id, ArtifactType.bear_case).content
        bull_conviction = float(bull["conviction"])
        bear_conviction = float(bear["conviction"])
        direction = "bullish" if bull_conviction >= bear_conviction else "bearish"
        expected_move = float(
            bull["expected_move_pct"] if direction == "bullish" else bear["expected_move_pct"]
        )
        equity = _account_equity(db)
        # the quote is fetched on every path (resume included): the risk
        # stage below sizes against it even when the structure already exists
        ctx = ToolContext(db, run_id=run_id, ticker=ticker)
        execute = ctx.executor(TOOLS)
        quote = execute("get_quote", {"ticker": ticker})["data"]
        spot = float(quote["price"])

        if existing_artifact(db, run_id, ArtifactType.structure) is None:
            # A missing chain source must not kill the run: the risk stage
            # falls back to a shares thesis when no structure is available.
            chain_reason = (
                "no chain contracts passed the hard checks (DTE/liquidity/spread/premium caps)"
            )
            diagnosis = {}
            try:
                chain = execute("get_options_chain", {"ticker": ticker})["data"]
                candidates = structurer_checks.candidate_structures(
                    chain,
                    direction=direction,
                    spot=spot,
                    expected_move_pct=expected_move,
                    account_equity=equity,
                )
                if not candidates:
                    diagnosis = structurer_checks.failure_histogram(chain)
            except Exception as exc:
                logger.warning("options chain unavailable for %s: %s", ticker, exc)
                candidates = []
                chain_reason = (
                    f"options chain unavailable ({type(exc).__name__}) - shares fallback used"
                )
            if not candidates:
                art = store_code_artifact(
                    db,
                    run,
                    agent_slug="structurer",
                    artifact_type=ArtifactType.structure,
                    ticker=ticker,
                    content={
                        "available": False,
                        "direction": direction,
                        "spot": spot,
                        "reason": chain_reason,
                        "diagnosis": diagnosis,
                    },
                )
                ctx.stamp_artifact(art.id)
                db.commit()
            else:
                db.commit()  # snapshots first; the LLM stage commits itself
                with session_factory() as db2:
                    run2 = db2.get(PipelineRun, run_id)
                    _, assist = run_agent_stage(
                        db2,
                        router,
                        run2,
                        AGENT_DEFS["structurer"],
                        task_text=(
                            "Pick the best structure for the directional case. "
                            "Choose ONLY from these code-checked candidates:\n"
                            + json.dumps(candidates, default=str)
                        ),
                        ticker=ticker,
                        extra_context=f"Direction: {direction}; expected move "
                        f"{expected_move}% ; spot {spot}",
                    )
                    validated = structurer_checks.validate_pick(
                        assist.picked.model_dump(), candidates
                    )
                    if validated is None:
                        validated = candidates[0]
                        note = "LLM pick was off-list; code fell back to the first candidate"
                    else:
                        note = "LLM pick validated against code candidates"
                    art = required_artifact(db2, run_id, ArtifactType.structure)
                    art.content = {
                        **art.content,
                        "available": True,
                        "validated_pick": validated,
                        "direction": direction,
                        "spot": spot,
                        "validation_note": note,
                    }
                    record_event(db2, event_type="structure.validated", summary=note, run_id=run_id)
                    db2.commit()
        else:
            db.commit()

    # ---- risk engine (deterministic) ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        structure = required_artifact(db, run_id, ArtifactType.structure).content
        equity = _account_equity(db)
        comparison = conviction_comparison(bull_conviction, bear_conviction)
        earnings_at = earnings.days_away(db, run_id)
        earnings_window = earnings.inside_entry_window(
            earnings_at, settings.entry_earnings_blackout_days
        )
        if earnings_window and earnings_at is not None:
            comparison += (
                f"; earnings on {earnings_at[1]} in {earnings_at[0]} day(s): inside the "
                f"{settings.entry_earnings_blackout_days}-day entry window, sized at half risk"
            )
        if structure.get("available"):
            pick = structure["validated_pick"]
            rc = risk_engine.check_option_trade(
                db,
                account_equity=equity,
                premium_per_contract=float(pick["est_premium_per_contract"]),
                dte=int(pick["dte"]),
                sector=sector,
                risk_scale=0.5 if earnings_window else 1.0,
            )
            sized_direction = str(structure.get("direction") or direction)
            direction_note = f"{comparison}; option structure sized on the {sized_direction} side"
        else:
            # No valid option structure: risk-check a shares fallback with a
            # provisional stop half the bull's expected move away. The swing
            # book is LONG-ONLY, so the fallback is always sized as a long:
            # sizing the bear's side put the stop above entry, failed the
            # check, and told the investor "no_trade regardless" (TSLA,
            # 2026-11-09) - a bogus refusal, not a risk finding.
            long_move = abs(float(bull.get("expected_move_pct") or 0)) or 4.0
            stop = _provisional_stop("bullish", spot, long_move)
            rc = _provisional_shares_check(
                db,
                equity=equity,
                spot=spot,
                stop=stop,
                sector=sector,
                risk_scale=0.5 if earnings_window else 1.0,
            )
            sized_direction = "bullish"
            direction_note = (
                f"{comparison}; a long was still sized at {rc.max_qty} shares for your judgment"
            )
        bull_audit = evidence_audit(bull.get("key_evidence") or [])
        bear_audit = evidence_audit(bear.get("key_evidence") or [])
        store_code_artifact(
            db,
            run,
            agent_slug="risk-engine",
            artifact_type=ArtifactType.risk_check,
            ticker=ticker,
            content={
                **rc.to_content(),
                "account_equity": equity,
                "structure_available": bool(structure.get("available")),
                "sized_direction": sized_direction,
                "bull_conviction": bull_conviction,
                "bear_conviction": bear_conviction,
                "direction_note": direction_note,
                "evidence_audit": {"bull": bull_audit, "bear": bear_audit},
                "evidence_note": evidence_note(bull_audit, bear_audit),
                "note": "binding for the Investor Agent; re-checked at execution",
            },
        )
        db.commit()

    # ---- investor verdict ----
    with session_factory() as db:
        run = db.get(PipelineRun, run_id)
        prior_thesis = db.scalar(select(TradeThesis).where(TradeThesis.run_id == run_id))
        if prior_thesis is not None:  # resume path: never duplicate a thesis
            status = (
                RunStatus.awaiting_approval
                if prior_thesis.status == ThesisStatus.proposed
                else RunStatus.done
            )
            return _done(
                db, run, "thesis already exists for this run", prior_thesis.id, status=status
            )
        _positions = risk_engine.open_positions(db)
        _book = (
            "; ".join(
                f"{p.ticker} {p.instrument.value} "
                f"${p.qty * p.avg_price * (100 if p.instrument == Instrument.option else 1):,.0f}"
                f" ({p.sector or 'UNKNOWN'})"
                for p in _positions
            )
            or "empty"
        )
        _budget_text = swing_budget_text(db)
        from midas.scheduler.monitor import recent_lessons

        _lessons = recent_lessons(db)
        _lessons_block = (
            (
                "\nLESSONS from recently closed trades (earned "
                "with real outcomes; weigh them): " + " | ".join(_lessons)
            )
            if _lessons
            else ""
        )
        risk_content = required_artifact(db, run_id, ArtifactType.risk_check).content
        _case_note = str(risk_content.get("direction_note") or "")
        _case_block = (
            (
                f"\nCASE COMPARISON: {_case_note}. Code owns size: a small or "
                "fractional max_qty is never a reason to refuse."
            )
            if _case_note
            else ""
        )
        _evidence = str(risk_content.get("evidence_note") or "")
        if _evidence:
            _case_block += "\n" + _evidence
        verdict_task = _task(
            "Issue your structured verdict for this candidate. The risk_check document is binding."
        )
        verdict_art, verdict = run_agent_stage(
            db,
            router,
            run,
            AGENT_DEFS["investor"],
            task_text=verdict_task,
            ticker=ticker,
            extra_context=(
                "CURRENT PORTFOLIO (weigh concentration and correlation - a "
                "candidate that duplicates existing exposure adds less than "
                f"its standalone case suggests): {_book}. {_budget_text}; "
                f"{len(_positions)}/{settings.max_open_positions} position "
                "slots used." + _case_block + _lessons_block
            ),
        )
        # ---- deterministic sanity gate against the live quote ----
        gate_ctx = ToolContext(db, run_id=run_id, ticker=ticker)
        live = float(gate_ctx.executor(TOOLS)("get_quote", {"ticker": ticker})["data"]["price"])
        _sc = existing_artifact(db, run_id, ArtifactType.screen_context)
        _tech = (_sc.content.get("technical") or {}) if _sc is not None else {}
        _atr = _tech.get("atr14")
        _earnings_at = earnings.days_away(db, run_id)
        issues = verdict_checks.problems(
            verdict, live, atr=_atr, earnings=_earnings_at, technical=_tech
        )
        if issues:
            record_event(
                db,
                event_type="verdict.rejected_sanity",
                summary=f"{ticker}: verdict levels failed the sanity gate; re-prompting once",
                run_id=run_id,
                subject_type="artifact",
                subject_id=verdict_art.id,
                payload={"problems": issues, "live_quote": live},
            )
            db.commit()
            verdict_art, verdict = run_agent_stage(
                db,
                router,
                run,
                AGENT_DEFS["investor"],
                task_text=verdict_task,
                ticker=ticker,
                extra_context=(
                    "YOUR PREVIOUS VERDICT WAS REJECTED by the deterministic sanity gate: "
                    + "; ".join(issues)
                    + f". The live quote is ${live:.2f}. The order fills only inside the "
                    "entry zone and at or above the prior close, so the zone runs from the "
                    "last close up; the stop sits under the swing low, at least "
                    f"{settings.min_stop_atr:g} ATR (atr14) below the lowest fill the zone "
                    "allows and 2-25% below the zone high; the first target is the technical "
                    "block's `levels.target` (for a pullback, the retest of the 20-day high) "
                    f"and must pay {settings.min_reward_to_risk:g}x the stop distance from "
                    "the zone high. Inside the "
                    f"{settings.entry_earnings_blackout_days}-day earnings window a trade "
                    "needs earnings_play true (half size) or no_trade. If the structure does "
                    "not pay, the answer is no_trade: do not lower the zone or stretch the "
                    "target to make the numbers work."
                ),
                force_new_version=True,
            )
            gate_ctx.stamp_artifact(verdict_art.id)
            issues = verdict_checks.problems(
                verdict, live, atr=_atr, earnings=_earnings_at, technical=_tech
            )
            if issues:
                record_event(
                    db,
                    event_type="verdict.rejected_sanity",
                    summary=f"{ticker}: corrected verdict still fails the sanity gate; no thesis",
                    run_id=run_id,
                    subject_type="artifact",
                    subject_id=verdict_art.id,
                    payload={"problems": issues, "live_quote": live},
                )
                return _done(db, run, "verdict failed the sanity gate twice: " + "; ".join(issues))
        gate_ctx.stamp_artifact(verdict_art.id)
        structure = required_artifact(db, run_id, ArtifactType.structure).content

        if verdict.verdict != "trade":
            return _done(db, run, f"no_trade: {verdict.no_trade_reason}")
        if not risk_content["ok"]:
            record_event(
                db,
                event_type="verdict.overridden",
                summary=f"{ticker}: Investor said trade but the risk check failed - "
                "code wins; no thesis created",
                run_id=run_id,
                payload={"risk_checks": risk_content["checks"]},
            )
            return _done(db, run, "trade verdict overridden by failed risk check")
        if verdict.instrument == "option" and not structure.get("available"):
            record_event(
                db,
                event_type="verdict.inconsistent",
                summary=f"{ticker}: option verdict but no structure passed the "
                "hard checks - no thesis created",
                run_id=run_id,
            )
            return _done(db, run, "option verdict without a valid structure")

        thesis = TradeThesis(
            run_id=run_id,
            verdict_artifact_id=verdict_art.id,
            ticker=ticker,
            direction=Direction(verdict.direction),
            instrument=Instrument(verdict.instrument),
            entry_zone_low=verdict.entry_zone_low,
            entry_zone_high=verdict.entry_zone_high,
            stop_price=verdict.stop_price,
            targets=verdict.targets,
            thesis_summary=verdict.thesis_summary,
            invalidators=verdict.what_invalidates_this,
            review_schedule=verdict.review_schedule.model_dump(),
        )
        db.add(thesis)
        db.flush()
        if verdict.instrument == "option":
            pick = structure["validated_pick"]
            strategy = OptionStrategy(pick["strategy"])
            db.add(
                OptionStructure(
                    thesis_id=thesis.id,
                    underlying=ticker,
                    strategy=strategy,
                    option_type=OptionType.call if "call" in strategy.value else OptionType.put,
                    expiry=date.fromisoformat(pick["expiry"]),
                    dte_at_entry=int(pick["dte"]),
                    long_strike=float(pick["long_strike"]),
                    short_strike=(
                        float(pick["short_strike"])
                        if pick.get("short_strike") is not None
                        else None
                    ),
                    est_premium_per_contract=float(pick["est_premium_per_contract"]),
                    contracts=int(risk_content["max_qty"]),
                    liquidity=pick.get("liquidity", {}),
                    checks=pick.get("checks", {}),
                )
            )

        record_event(
            db,
            event_type="thesis.proposed",
            summary=f"{ticker}: {verdict.direction} {verdict.instrument} thesis proposed",
            actor_type=ActorType.agent,
            run_id=run_id,
            subject_type="thesis",
            subject_id=thesis.id,
        )

        if settings.autonomy_level >= 1:
            thesis.status = ThesisStatus.approved
            record_event(
                db,
                event_type="thesis.approved",
                summary=f"{ticker}: thesis auto-approved at autonomy L"
                f"{settings.autonomy_level} (paper)",
                actor_type=ActorType.agent,
                run_id=run_id,
                subject_type="thesis",
                subject_id=thesis.id,
            )
            return _done(db, run, "thesis auto-approved (paper)", thesis.id)

        db.add(
            ApprovalRequest(
                run_id=run_id,
                subject_type="thesis",
                subject_id=thesis.id,
                title=f"Approve {ticker} {verdict.direction} {verdict.instrument} thesis",
                summary=verdict.thesis_summary,
                context={
                    "entry": [verdict.entry_zone_low, verdict.entry_zone_high],
                    "stop": verdict.stop_price,
                    "targets": verdict.targets,
                    "invalidates": verdict.what_invalidates_this,
                },
                blocking=True,
            )
        )
        record_event(
            db,
            event_type="approval.requested",
            summary=f"{ticker}: thesis awaits operator approval (L0)",
            run_id=run_id,
            subject_type="thesis",
            subject_id=thesis.id,
        )
        return _done(
            db,
            run,
            "thesis proposed; awaiting approval",
            thesis.id,
            status=RunStatus.awaiting_approval,
        )


def _provisional_shares_check(
    db: Session, *, equity: float, spot: float, stop: float, sector: str, risk_scale: float = 1.0
):
    """The committee's shares sizing: the same capped size the executor will
    use (cash cap included), so the two risk checks cannot disagree."""
    return risk_engine.check_shares_trade(
        db,
        account_equity=equity,
        entry_price=spot,
        stop_price=stop,
        sector=sector,
        risk_scale=risk_scale,
        spendable_cash=risk_engine.spendable_cash_usd(db),
    )


def swing_budget_text(db: Session) -> str:
    """The swing book's budget as the committee is told it: what is deployed
    and the room left, the same number the cycle gate and the executor use
    (core allocation, cash and waiting theses already taken out)."""
    deployed = risk_engine.open_notional_usd(db)
    room = max(risk_engine.swing_room_usd(db, _account_equity(db)), 0.0)
    return f"Swing book: ${deployed:,.2f} deployed, ${room:,.2f} of room left for a new position"


def _account_equity(db: Session) -> float:
    from midas.execution.paper_broker import get_account

    return get_account(db)["equity"]


def _provisional_stop(direction: str, spot: float, expected_move_pct: float) -> float:
    half_move = abs(expected_move_pct) / 2 / 100
    return spot * (1 - half_move) if direction == "bullish" else spot * (1 + half_move)
