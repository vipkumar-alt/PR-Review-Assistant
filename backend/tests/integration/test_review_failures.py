"""Terminal failures are fenced, sanitized, and do not get reclaimed."""

import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete, select

from app.db.models import Job, Review, ReviewEvent, ReviewFile
from app.db.session import create_engine, create_session_factory
from app.integrations.fakes import ScriptedModelProvider
from app.services.budgets import BudgetExceeded
from app.services.cancellation import request_cancellation
from app.services.github import GitHubReadError
from app.services.graph_jobs import GraphJobHandler
from app.services.job_failure import TerminalJobFailure
from app.services.job_leases import JobLeaseService
from app.services.review_generation import NoReviewableContext
from app.services.review_worker import review_handlers
from app.services.worker_dispatch import dispatch_one


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        (GitHubReadError("secret provider text", kind="permission"), "github_permission"),
        (GitHubReadError("secret rate-limit text", kind="rate_limited"), "github_rate_limited"),
        (NoReviewableContext("secret context"), "no_context"),
        (NoReviewableContext("secret context"), "unsupported_scope"),
        (RuntimeError("secret unexpected error"), "unexpected_error"),
        (BudgetExceeded("tool_calls"), "budget_exhausted"),
    ],
)
async def test_known_graph_failures_are_terminal(settings, monkeypatch, failure, expected) -> None:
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
    settings = settings.model_copy(
        update={"model_context_tokens": 128000, "checkpoint_database_url": url}
    )

    async def fail(*args):
        raise failure

    monkeypatch.setattr(GraphJobHandler, "__call__", fail)
    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
            if expected == "unsupported_scope":
                session.add(
                    ReviewFile(
                        review_id=review_id,
                        path="README.md",
                        status="added",
                        revision="a" * 40,
                        side="RIGHT",
                        skip_reason="unsupported_language",
                    )
                )
        async with httpx.AsyncClient() as client:
            handlers = review_handlers(settings, factory, leases, client, ScriptedModelProvider([]))
            assert await dispatch_one(
                engine, leases, handlers, owner="terminal", lease_seconds=30, heartbeat_seconds=1
            )
            assert not await dispatch_one(
                engine, leases, handlers, owner="retry", lease_seconds=30, heartbeat_seconds=1
            )
        async with factory() as session:
            review = await session.get(Review, review_id)
            job = await session.scalar(select(Job).where(Job.review_id == review_id))
            events = list(
                await session.scalars(select(ReviewEvent).where(ReviewEvent.review_id == review_id))
            )
            status = "unsupported" if expected == "unsupported_scope" else "failed"
            assert review is not None and review.status == status and review.error == expected
            assert job is not None and job.status == "failed" and job.error == expected
            assert "secret" not in str([event.payload for event in events])
            assert "active_clock" not in review.usage
            if expected == "budget_exhausted":
                assert review.usage["failure_budget_kind"] == "tool_calls"
                assert any(event.payload.get("budget_kind") == "tool_calls" for event in events)
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancellation_wins_over_terminal_failure() -> None:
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

    async def fail(lease):
        assert await request_cancellation(factory, review_id)
        raise TerminalJobFailure("github_error")

    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        assert await dispatch_one(
            engine, leases, {"start": fail}, owner="cancel", lease_seconds=30, heartbeat_seconds=1
        )
        async with factory() as session:
            review = await session.get(Review, review_id)
            job = await session.scalar(select(Job).where(Job.review_id == review_id))
            assert review is not None and review.status == "cancelled" and review.error is None
            assert job is not None and job.status == "cancelled"
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
