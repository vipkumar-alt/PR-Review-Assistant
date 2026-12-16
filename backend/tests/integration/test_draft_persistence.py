"""No-findings draft remains local and replay-safe."""

import os
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import delete, func, select

from app.db.models import Decision, Finding, Job, PublicationAttempt, Review, ReviewEvent
from app.db.session import create_engine, create_session_factory
from app.graph.contracts import ReviewOutput
from app.services.draft_persistence import DraftConflict, persist_initial_draft
from app.services.job_leases import JobLeaseService
from app.services.review_acquisition import persist_review_inputs
from app.services.review_feedback import FeedbackReview
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("with_feedback", [False, True])
async def test_no_findings_draft_is_persisted_without_decision_or_publication(
    with_feedback,
) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        row = await (await conn.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    repo = RepositorySnapshot(id=1, owner="owner", name="repo")
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=repo,
        head_repository=repo,
        base_sha="a" * 40,
        merge_base_sha="b" * 40,
        head_sha="c" * 40,
        changed_files=0,
    )
    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id, pr_url="https://github.com/owner/repo/pull/1", status="running"
                )
            )
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        lease = await leases.claim("draft-empty", 60)
        assert lease is not None and lease.review_id == review_id
        await persist_review_inputs(leases, lease, snapshot, ())
        result = ReviewOutput(outcome="no_findings", findings=())
        feedback = FeedbackReview(result, True, "budget_exhausted", 2, 1) if with_feedback else None
        generation = uuid4()
        first = await persist_initial_draft(
            result, leases, lease, generation_id=generation, feedback=feedback
        )
        second = await persist_initial_draft(
            result, leases, lease, generation_id=generation, feedback=feedback
        )
        assert first == second and (first.revision, first.accepted_count, first.rejected_count) == (
            1,
            0,
            0,
        )
        with pytest.raises(DraftConflict):
            await persist_initial_draft(result, leases, lease, generation_id=uuid4())
        if feedback is not None:
            with pytest.raises(DraftConflict):
                await persist_initial_draft(
                    result,
                    leases,
                    lease,
                    generation_id=generation,
                    feedback=FeedbackReview(result, True, "provider_error", 2, 1),
                )
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.status == "running" and review.draft_revision == 1
            if feedback is not None:
                assert review.coverage["validation_feedback"] == {
                    "partial": True,
                    "stop_reason": "budget_exhausted",
                    "rejected_attempts": 2,
                    "feedback_rounds": 1,
                }
            for model in (Finding, Decision, PublicationAttempt):
                assert (
                    await session.scalar(
                        select(func.count()).select_from(model).where(model.review_id == review_id)
                    )
                    == 0
                )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ReviewEvent)
                    .where(ReviewEvent.review_id == review_id, ReviewEvent.type == "draft_prepared")
                )
                == 1
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
