"""Exercise reusable graph-job recovery with a minimal test-only graph."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import TypedDict
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import delete, select, update

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.services.decisions import save_local_decision
from app.services.graph_jobs import GraphJobHandler, GraphRecoveryError
from app.services.job_leases import JobLeaseService
from app.services.submission import submit_review
from app.services.worker_dispatch import dispatch_one


class MinimalState(TypedDict, total=False):
    review_id: str
    decision_id: str


@pytest.mark.asyncio
async def test_handler_recovers_interrupted_and_completed_checkpoints() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        result = await (await conn.execute("SELECT current_database()")).fetchone()
        if not result or not result[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    calls = 0

    def pause(_: MinimalState) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"decision_id": interrupt("confirm")}

    def build(saver):
        builder = StateGraph(MinimalState)
        builder.add_node("pause", pause)
        builder.add_edge(START, "pause")
        builder.add_edge("pause", END)
        return builder.compile(checkpointer=saver)

    def handler() -> GraphJobHandler:
        return GraphJobHandler(factory, leases, url, build)

    async def expire(kind: str) -> None:
        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.review_id == review_id, Job.kind == kind)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )

    try:
        first = handler()
        first._reconcile = AsyncMock(side_effect=RuntimeError("crash before status commit"))
        with pytest.raises(RuntimeError, match="crash before status commit"):
            await dispatch_one(
                engine,
                leases,
                {"start": first},
                owner="first",
                lease_seconds=30,
                heartbeat_seconds=1,
            )
        await expire("start")
        assert await dispatch_one(
            engine,
            leases,
            {"start": handler()},
            owner="restart",
            lease_seconds=30,
            heartbeat_seconds=1,
        )
        assert calls == 1
        decision = await save_local_decision(
            factory,
            review_id=review_id,
            draft_revision=0,
            finding_ids=[],
            idempotency_key=str(uuid4()),
        )
        async with factory.begin() as session:
            await session.execute(
                update(Review).where(Review.id == review_id).values(head_sha="changed")
            )
        with pytest.raises(GraphRecoveryError, match="does not match"):
            await dispatch_one(
                engine,
                leases,
                {"resume": handler()},
                owner="stale",
                lease_seconds=30,
                heartbeat_seconds=1,
            )
        assert calls == 1
        async with factory.begin() as session:
            await session.execute(
                update(Review).where(Review.id == review_id).values(head_sha=None)
            )
        await expire("resume")
        resume = handler()
        resume._reconcile = AsyncMock(side_effect=RuntimeError("crash after resume checkpoint"))
        with pytest.raises(RuntimeError, match="crash after resume checkpoint"):
            await dispatch_one(
                engine,
                leases,
                {"resume": resume},
                owner="resume",
                lease_seconds=30,
                heartbeat_seconds=1,
            )
        await expire("resume")
        assert await dispatch_one(
            engine,
            leases,
            {"resume": handler()},
            owner="resume-restart",
            lease_seconds=30,
            heartbeat_seconds=1,
        )
        assert calls == 2
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.status == "completed"
            jobs = list(await session.scalars(select(Job).where(Job.review_id == review_id)))
            assert len(jobs) == 2 and all(job.status == "completed" for job in jobs)
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            state = await saver.aget({"configurable": {"thread_id": str(review_id)}})
            assert state is not None and state["channel_values"]["decision_id"] == str(decision)
            await saver.adelete_thread(str(review_id))
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
