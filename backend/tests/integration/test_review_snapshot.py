"""Read-only snapshot access for SSE recovery."""

from __future__ import annotations

import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete, select

from app.config import Settings
from app.db.models import Finding, Job, Review, ReviewFile, SourceOutcome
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
            session.add_all(
                [
                    ReviewFile(
                        review_id=first,
                        path="README.md",
                        side="RIGHT",
                        revision="a" * 40,
                        status="added",
                        skip_reason="unsupported_language",
                        scope_data={"status": "skipped"},
                    ),
                    ReviewFile(
                        review_id=second,
                        path="private.py",
                        side="RIGHT",
                        revision="a" * 40,
                        status="added",
                        skip_reason="unsafe",
                    ),
                    SourceOutcome(
                        review_id=first,
                        source_repo="1",
                        revision="a" * 40,
                        path="large.py",
                        side="RIGHT",
                        status="oversized",
                    ),
                    SourceOutcome(
                        review_id=second,
                        source_repo="1",
                        revision="a" * 40,
                        path="private.py",
                        side="RIGHT",
                        status="provider_error",
                    ),
                ]
            )
            session.add(
                Finding(
                    review_id=first,
                    stable_id="provisional",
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
            assert response.json()["files"] == [
                {
                    "path": "README.md",
                    "side": "RIGHT",
                    "skip_reason": "unsupported_language",
                    "scope_status": "skipped",
                }
            ]
            assert response.json()["source_limitations"] == [
                {
                    "path": "large.py",
                    "side": "RIGHT",
                    "status": "oversized",
                    "repository_id": "1",
                    "revision": "a" * 40,
                    "failure_kind": None,
                }
            ]
            assert response.json()["error"] is None
            assert (await client.get(f"/api/reviews/{uuid4()}")).status_code == 404
            assert (await client.get(f"/api/reviews/{first}")).status_code == 200
        async with factory.begin() as session:
            review = await session.get(Review, first)
            assert review is not None
            review.status = "failed"
            review.error = "model_error"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.get(f"/api/reviews/{first}")
            assert response.json()["error"] == "model_error"
        async with factory() as session:
            jobs = list(await session.scalars(select(Job).where(Job.review_id == first)))
            assert len(jobs) == 1 and jobs[0].status == "queued" and jobs[0].attempts == 0
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([first, second])))
        await engine.dispose()
