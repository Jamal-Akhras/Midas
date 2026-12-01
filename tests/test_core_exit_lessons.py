"""2026-12-02: a core rebalance exit is not a swing trade.

The 2026-12-01 rebalance sold two ETFs. Both were scored, sent to the
post-mortem (which wrote lessons about a stop the position never had), fed
to committees as lessons, and counted against the daily realized loss limit.
Core exits stay in the outcome ledger; they get no post-mortem, feed no
lesson, and do not count toward the swing book's realized loss floor."""

import pytest
from sqlalchemy import select

from midas.config import settings
from midas.models import (
    CORE_BOOK,
    ArtifactType,
    Position,
    ResearchArtifact,
    TradeOutcome,
    TradeThesis,
)
from midas.models.domain import PipelineRun, RunKind
from midas.risk import engine
from midas.scheduler import monitor
from tests.test_postmortem_record import _closed_trade


@pytest.fixture(autouse=True)
def _demo(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)


def _make_core(db, outcome: TradeOutcome) -> None:
    db.get(Position, outcome.position_id).book = CORE_BOOK
    db.get(TradeThesis, outcome.thesis_id).book = CORE_BOOK
    db.flush()


def _postmortem_artifacts(db):
    return db.scalars(
        select(ResearchArtifact).where(ResearchArtifact.artifact_type == ArtifactType.post_mortem)
    ).all()


def test_a_core_exit_gets_no_postmortem(factory, demo_router):
    with factory() as db:
        outcome = _closed_trade(db, "BOLT")
        _make_core(db, outcome)
        oid = outcome.id
        db.commit()
    assert monitor.run_post_mortems(factory, demo_router, [oid]) == []
    with factory() as db:
        assert _postmortem_artifacts(db) == []
        assert (
            db.scalars(select(PipelineRun).where(PipelineRun.kind == RunKind.post_mortem)).all()
            == []
        )
        assert db.get(TradeOutcome, oid) is not None  # still in the ledger


def test_a_core_postmortem_already_in_the_database_is_not_fed(factory):
    with factory() as db:
        core_outcome = _closed_trade(db, "BOLT")
        _make_core(db, core_outcome)
        swing_outcome = _closed_trade(db, "DUNE")
        for outcome, lesson in ((core_outcome, "core lesson"), (swing_outcome, "swing lesson")):
            run = PipelineRun(kind=RunKind.post_mortem, ticker="X", position_id=outcome.position_id)
            db.add(run)
            db.flush()
            db.add(
                ResearchArtifact(
                    run_id=run.id,
                    ticker="X",
                    agent_slug="postmortem",
                    artifact_type=ArtifactType.post_mortem,
                    content={"lesson": lesson, "lesson_grounded": True},
                )
            )
        db.flush()
        assert monitor.recent_lessons(db) == ["swing lesson"]


def test_a_core_exit_does_not_trip_the_realized_loss_limit(db):
    outcome = _closed_trade(db, "BOLT")
    _make_core(db, outcome)
    outcome.pnl_usd = -3500.0
    db.flush()
    assert engine.loss_limits_breached(db, account_equity=100_000) is None


def test_a_swing_exit_still_trips_the_realized_loss_limit(db):
    outcome = _closed_trade(db, "DUNE")
    outcome.pnl_usd = -3500.0
    db.flush()
    assert "daily loss limit" in engine.loss_limits_breached(db, account_equity=100_000)
