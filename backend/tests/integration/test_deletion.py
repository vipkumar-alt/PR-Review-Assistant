"""Local deletion rejects unsafe states and survives interrupted cleanup."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, select, update

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.services.deletion import DeletionConflictError, delete_local_review
from app.services.job_leases import JobLeaseService


@pytest.mark.asyncio
async def test_deletion_marker_blocks_claims_and_allows_cleanup_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    review_id = uuid4()
    config = {"configurable": {"thread_id": str(review_id), "checkpoint_ns": ""}}
    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id,
                    pr_url="https://github.com/a/b/pull/1",
                    status="awaiting_approval",
                    publication_status="unknown",
                )
            )
            await session.flush()
            session.add(
                Job(review_id=review_id, kind="resume", status="queued", action_key="resume")
            )
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            await saver.aput(
                config, empty_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {}
            )
        with pytest.raises(DeletionConflictError, match="publication"):
            await delete_local_review(engine, factory, review_id=review_id, checkpoint_url=url)
        async with factory.begin() as session:
            review = await session.get(Review, review_id)
            assert review is not None
            review.publication_status = "not_requested"
            await session.execute(
                update(Job).where(Job.review_id == review_id).values(status="running")
            )
        with pytest.raises(DeletionConflictError, match="running job"):
            await delete_local_review(engine, factory, review_id=review_id, checkpoint_url=url)
        async with factory.begin() as session:
            await session.execute(
                update(Job).where(Job.review_id == review_id).values(status="queued")
            )

        @asynccontextmanager
        async def failed_connection(_: str):
            raise RuntimeError("simulated checkpoint outage")
            yield

        with monkeypatch.context() as patch:
            patch.setattr(AsyncPostgresSaver, "from_conn_string", failed_connection)
            with pytest.raises(RuntimeError, match="checkpoint outage"):
                await delete_local_review(engine, factory, review_id=review_id, checkpoint_url=url)
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.deletion_requested
            assert (
                await session.scalar(select(Job.status).where(Job.review_id == review_id))
                == "cancelled"
            )
        assert await JobLeaseService(factory).claim("worker", 30) is None
        assert await delete_local_review(engine, factory, review_id=review_id, checkpoint_url=url)
        async with factory() as session:
            assert await session.get(Review, review_id) is None
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            assert await saver.aget(config) is None
        assert not await delete_local_review(
            engine, factory, review_id=review_id, checkpoint_url=url
        )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
