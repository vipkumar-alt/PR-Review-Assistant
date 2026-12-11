"""Verify submission atomicity using an explicitly configured PostgreSQL test database."""

from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from sqlalchemy import delete, select

from app.db.models import Job, Review
from app.db.repositories import JobRepository
from app.db.session import create_engine, create_session_factory
from app.services.submission import submit_review


@pytest.mark.asyncio
async def test_submission_commits_both_and_rolls_back_both_on_failure(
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
    successful_id: uuid.UUID | None = None
    failed_id: uuid.UUID | None = None
    original_create = JobRepository.create_start

    async def fail_after_job_insert(self: JobRepository, review_id: uuid.UUID) -> Job:
        nonlocal failed_id
        failed_id = review_id
        await original_create(self, review_id)
        raise RuntimeError("simulated failure after both inserts")

    try:
        successful_id = await submit_review(
            factory, pr_url="https://github.com/example/project/pull/1", model="fake-model"
        )
        async with factory() as session:
            assert await session.get(Review, successful_id) is not None
            result_jobs = await session.scalars(select(Job).where(Job.review_id == successful_id))
            job = result_jobs.one()
            assert (job.kind, job.status, job.action_key) == ("start", "queued", "start")

        monkeypatch.setattr(JobRepository, "create_start", fail_after_job_insert)
        with pytest.raises(RuntimeError, match="simulated failure"):
            await submit_review(
                factory, pr_url="https://github.com/example/project/pull/2", model="fake-model"
            )
        assert failed_id is not None
        async with factory() as session:
            assert await session.get(Review, failed_id) is None
            assert (
                await session.scalars(select(Job).where(Job.review_id == failed_id))
            ).first() is None
    finally:
        if successful_id is not None:
            async with factory.begin() as session:
                await session.execute(delete(Review).where(Review.id == successful_id))
        await engine.dispose()
