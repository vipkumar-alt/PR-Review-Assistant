"""Read-only snapshot access for SSE recovery."""

from __future__ import annotations

import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete, select

from app.config import Settings
from app.db.models import Finding, Job, Review
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.services.submission import submit_review


@pytest.mark.asyncio
async def test_snapshot_is_review_scoped_and_does_not_schedule_work(settings: Settings) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        row = await (await conn.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    app = create_app(settings)
    app.state.database_engine = engine
    first = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    second = await submit_review(factory, pr_url="https://github.com/a/b/pull/2", model="fake")
    try:
        async with factory.begin() as session:
            session.add(
                Finding(
                    review_id=second,
                    stable_id="other",
                    draft_revision=0,
                    original={},
                    current={},
                    severity="low",
                    category="correctness",
                    location={},
                    evidence=[],
                    disposition="pending",
                )
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.get(f"/api/reviews/{first}")
            assert response.status_code == 200
            assert response.json()["findings"] == []
            assert response.json()["status"] == "queued"
            assert (await client.get(f"/api/reviews/{uuid4()}")).status_code == 404
            assert (await client.get(f"/api/reviews/{first}")).status_code == 200
        async with factory() as session:
            jobs = list(await session.scalars(select(Job).where(Job.review_id == first)))
            assert len(jobs) == 1 and jobs[0].status == "queued" and jobs[0].attempts == 0
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([first, second])))
        await engine.dispose()
