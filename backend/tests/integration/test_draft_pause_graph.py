"""Exercise draft persistence, interrupt and resume with a fake generator."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, select, update

from app.db.models import Job, Review, ReviewEvent
from app.db.session import create_engine, create_session_factory
from app.graph import draft_pause
from app.graph.contracts import ReviewOutput
from app.services.decisions import save_local_decision
from app.services.graph_jobs import GraphJobHandler
from app.services.job_leases import JobLeaseService, LeaseLostError
from app.services.review_acquisition import persist_review_inputs
from app.services.review_feedback import FeedbackReview
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.submission import submit_review
from app.services.worker_dispatch import dispatch_one


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_point", ["before_commit", "after_commit"])
async def test_draft_commit_crash_recovery_and_decision_resume(monkeypatch, crash_point) -> None:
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
    review_id = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    repo = RepositorySnapshot(id=1, owner="a", name="b")
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=repo,
        head_repository=repo,
        base_sha="a" * 40,
        merge_base_sha="b" * 40,
        head_sha="c" * 40,
        changed_files=0,
    )
    calls = 0
    original = draft_pause.persist_initial_draft
    crash = True

    async def generate():
        nonlocal calls
        calls += 1
        if crash_point == "before_commit" and calls == 1:
            raise LeaseLostError("crash during generation")
        return FeedbackReview(
            ReviewOutput(outcome="no_findings", findings=()), False, "complete", 0, 0
        )

    async def crash_after_commit(*args, **kwargs):
        nonlocal crash
        result = await original(*args, **kwargs)
        if crash and crash_point == "after_commit":
            crash = False
            raise RuntimeError("crash after draft commit")
        return result

    monkeypatch.setattr(draft_pause, "persist_initial_draft", crash_after_commit)

    async def handle(lease):
        await persist_review_inputs(leases, lease, snapshot, ())

        def build(saver):
            return draft_pause.build_draft_pause_graph(
                leases=leases, lease=lease, generate=generate, checkpointer=saver
            )

        await GraphJobHandler(factory, leases, url, build)(lease)

    async def dispatch(kind):
        return await dispatch_one(
            engine,
            leases,
            {kind: handle},
            owner="draft-test",
            lease_seconds=30,
            heartbeat_seconds=1,
        )

    try:
        exception = LeaseLostError if crash_point == "before_commit" else RuntimeError
        with pytest.raises(exception, match="crash"):
            await dispatch("start")
        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.review_id == review_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        assert await dispatch("start")
        assert calls == (2 if crash_point == "before_commit" else 1)
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.status == "awaiting_approval"
            assert review.draft_revision == 1
            assert review.coverage["generation_recovery"]["restarted"] == (
                crash_point == "before_commit"
            )
            assert review.coverage["validation_feedback"]["partial"] == (
                crash_point == "before_commit"
            )
            events = list(
                await session.scalars(
                    select(ReviewEvent).where(
                        ReviewEvent.review_id == review_id, ReviewEvent.type == "draft_prepared"
                    )
                )
            )
            assert len(events) == 1
        decision = await save_local_decision(
            factory,
            review_id=review_id,
            draft_revision=1,
            finding_ids=[],
            idempotency_key=str(uuid4()),
        )
        assert await dispatch("resume")
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.status == "completed"
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            state = await saver.aget({"configurable": {"thread_id": str(review_id)}})
            assert state is not None and state["channel_values"]["decision_id"] == str(decision)
            await saver.adelete_thread(str(review_id))
        assert calls == (2 if crash_point == "before_commit" else 1)
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
