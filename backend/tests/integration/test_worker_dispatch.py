"""Exercise thread locks and lease-loss handling with a fake async handler."""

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
from app.services.cancellation import request_cancellation
from app.services.job_leases import JobLease, JobLeaseService, LeaseLostError
from app.services.worker_dispatch import dispatch_one


@pytest.mark.asyncio
async def test_dispatch_prevents_overlap_and_stops_after_lease_loss() -> None:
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
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow_handler(_: JobLease) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        first = asyncio.create_task(
            dispatch_one(
                engine,
                leases,
                {"start": slow_handler},
                owner="first",
                lease_seconds=3,
                heartbeat_seconds=0.1,
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.review_id == review_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        second_started = False

        async def second_handler(_: JobLease) -> None:
            nonlocal second_started
            second_started = True

        assert not await dispatch_one(
            engine,
            leases,
            {"start": second_handler},
            owner="second",
            lease_seconds=3,
            heartbeat_seconds=0.1,
        )
        assert not second_started
        with pytest.raises(LeaseLostError):
            await asyncio.wait_for(first, 5)
        assert stopped.is_set()
        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.review_id == review_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        assert await dispatch_one(
            engine,
            leases,
            {"start": second_handler},
            owner="third",
            lease_seconds=3,
            heartbeat_seconds=0.1,
        )
        async with factory() as session:
            assert (
                await session.scalar(select(Job.status).where(Job.review_id == review_id))
                == "completed"
            )
        assert second_started
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_dispatch_cancels_running_handler_and_finalizes_status() -> None:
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
    started, stopped = asyncio.Event(), asyncio.Event()

    async def handler(_: JobLease) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        task = asyncio.create_task(
            dispatch_one(
                engine,
                leases,
                {"start": handler},
                owner="worker",
                lease_seconds=3,
                heartbeat_seconds=0.1,
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        assert await request_cancellation(factory, review_id)
        assert await asyncio.wait_for(task, 5)
        assert stopped.is_set()
        async with factory() as session:
            assert (
                await session.scalar(select(Review.status).where(Review.id == review_id))
                == "cancelled"
            )
            assert (
                await session.scalar(select(Job.status).where(Job.review_id == review_id))
                == "cancelled"
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
