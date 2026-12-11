"""Cooperative cancellation using an isolated PostgreSQL test database."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import delete, select

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.services.cancellation import (
    CancellationRequested,
    check_cancellation,
    request_cancellation,
)
from app.services.external_guard import guarded_external_call
from app.services.job_leases import JobLeaseService
from app.services.submission import submit_review


@pytest.mark.asyncio
async def test_cancel_queued_and_active_reviews() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        result = await (await connection.execute("SELECT current_database()")).fetchone()
        if not result or not result[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    queued = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    active = None
    try:
        assert not await request_cancellation(factory, uuid4())
        assert await request_cancellation(factory, queued)
        assert await request_cancellation(factory, queued)
        async with factory() as session:
            assert (
                await session.scalar(select(Review.status).where(Review.id == queued))
                == "cancelled"
            )
            assert (
                await session.scalar(select(Job.status).where(Job.review_id == queued))
                == "cancelled"
            )
        active = await submit_review(factory, pr_url="https://github.com/a/b/pull/2", model="fake")
        leases = JobLeaseService(factory)
        lease = await leases.claim("test", 30)
        assert lease is not None and lease.review_id == active
        await check_cancellation(leases, lease)
        assert await request_cancellation(factory, active)
        with pytest.raises(CancellationRequested):
            await check_cancellation(leases, lease)
        operation = AsyncMock()
        with pytest.raises(CancellationRequested):
            await guarded_external_call(leases, lease, operation, timeout_seconds=1)
        operation.assert_not_called()
        async with factory() as session:
            assert await session.scalar(
                select(Review.cancellation_requested).where(Review.id == active)
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([queued, active])))
        await engine.dispose()
