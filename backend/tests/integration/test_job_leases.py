"""Lease contention and fencing tests on an explicitly selected test database."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import delete, select, update

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.services.job_leases import JobLeaseService, LeaseLostError


@pytest.mark.asyncio
async def test_competing_claims_expiry_and_fencing() -> None:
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
    review_id = uuid4()
    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add_all(
                [
                    Job(review_id=review_id, kind="start", status="queued", action_key="start"),
                    Job(review_id=review_id, kind="resume", status="queued", action_key="resume"),
                ]
            )
        results = await asyncio.gather(leases.claim("worker-a", 60), leases.claim("worker-b", 60))
        claimed = [lease for lease in results if lease is not None]
        assert len(claimed) == 1
        original = claimed[0]
        assert await leases.claim("worker-c", 60) is None
        await leases.heartbeat(original, 60)

        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.id == original.job_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        replacement = await leases.claim("worker-c", 60)
        assert replacement is not None
        assert replacement.job_id == original.job_id
        assert replacement.attempt == original.attempt + 1
        with pytest.raises(LeaseLostError):
            await leases.heartbeat(original, 60)
        with pytest.raises(LeaseLostError):
            async with leases.fenced_transaction(original) as session:
                await session.execute(
                    update(Review).where(Review.id == review_id).values(status="running")
                )
        async with factory() as session:
            assert (
                await session.scalar(select(Review.status).where(Review.id == review_id))
                == "queued"
            )
        async with leases.fenced_transaction(replacement) as session:
            await session.execute(
                update(Review).where(Review.id == review_id).values(status="running")
            )
        await leases.heartbeat(replacement, 60)
        assert await leases.claim("worker-d", 60) is None
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
