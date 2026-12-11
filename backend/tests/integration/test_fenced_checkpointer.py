"""Real PostgreSQL lease fencing for LangGraph checkpoint writes."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, update

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.graph.fenced_checkpointer import fenced_checkpointer
from app.services.job_leases import JobLeaseService, LeaseLostError
from app.services.submission import submit_review


@pytest.mark.asyncio
async def test_stale_worker_cannot_write_checkpoint_or_pending_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        result = await (await connection.execute("SELECT current_database()")).fetchone()
        if not result or not result[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    try:
        lease = await leases.claim("checkpoint-test", 30)
        assert lease is not None and lease.review_id == review_id
        config = {"configurable": {"thread_id": str(review_id), "checkpoint_ns": ""}}
        checkpoint = empty_checkpoint()
        async with fenced_checkpointer(url, lease) as saver:
            saved_config = await saver.aput(
                config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {}
            )
            assert await saver.aget(config) is not None
            wrong_thread = {"configurable": {"thread_id": "another-review", "checkpoint_ns": ""}}
            with pytest.raises(LeaseLostError):
                await saver.aput(
                    wrong_thread,
                    empty_checkpoint(),
                    {"source": "input", "step": 1, "parents": {}},
                    {},
                )
            await leases.heartbeat(lease, 1)
            original_put = AsyncPostgresSaver.aput

            async def slow_put(self, *args, **kwargs):
                result = await original_put(self, *args, **kwargs)
                await asyncio.sleep(1.1)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(AsyncPostgresSaver, "aput", slow_put)
                with pytest.raises(LeaseLostError):
                    await saver.aput(
                        config,
                        empty_checkpoint(),
                        {"source": "input", "step": 1, "parents": {}},
                        {},
                    )
            restored = await saver.aget(config)
            assert restored is not None and restored["id"] == checkpoint["id"]
            async with factory.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == lease.job_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
                )
            with pytest.raises(LeaseLostError):
                await saver.aput(
                    config, empty_checkpoint(), {"source": "input", "step": 1, "parents": {}}, {}
                )
            with pytest.raises(LeaseLostError):
                await saver.aput_writes(saved_config, [("test", "value")], "task")
            restored = await saver.aget(config)
            assert restored is not None and restored["id"] == checkpoint["id"]
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            await saver.adelete_thread(str(review_id))
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
