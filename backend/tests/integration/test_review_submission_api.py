"""Review submission and history use local fake integrations and a test database."""

import asyncio
import os
from uuid import UUID

import httpx
import psycopg
import pytest
from sqlalchemy import delete, select

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.main import create_app


@pytest.mark.asyncio
async def test_retry_is_idempotent_and_creates_linked_job(settings) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    app = create_app(settings)
    app.state.database_engine = engine
    ids: list[UUID] = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            original_id = UUID(
                (
                    await client.post(
                        "/api/reviews", json={"pr_url": "https://github.com/a/b/pull/1"}
                    )
                ).json()["review_id"]
            )
            ids.append(original_id)
            path = f"/api/reviews/{original_id}/retry"
            assert (await client.post(path, json={"idempotency_key": "same"})).status_code == 409
            async with factory.begin() as session:
                original = await session.get(Review, original_id)
                original.status = "failed"
                original.publication_status = "unknown"
            assert (await client.post(path, json={"idempotency_key": "same"})).status_code == 409
            async with factory.begin() as session:
                original = await session.get(Review, original_id)
                original.publication_status = "not_requested"
            results = await asyncio.gather(
                *[client.post(path, json={"idempotency_key": "same"}) for _ in range(2)]
            )
            assert [response.status_code for response in results] == [202, 202]
            assert results[0].json() == results[1].json()
            new_id = UUID(results[0].json()["review_id"])
            ids.append(new_id)
            assert new_id != original_id
            snapshot = (await client.get(f"/api/reviews/{new_id}")).json()
            assert (
                snapshot["previous_review_id"] == str(original_id)
                and snapshot["status"] == "queued"
            )
            async with factory() as session:
                jobs = list(await session.scalars(select(Job).where(Job.review_id == new_id)))
                assert len(jobs) == 1 and jobs[0].kind == "start" and jobs[0].status == "queued"
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_(ids)))
        await engine.dispose()


@pytest.mark.asyncio
async def test_submission_history_pagination_and_validation(settings) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    app = create_app(settings)
    app.state.database_engine = engine
    ids = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            for suffix in ("1/", "2"):
                response = await client.post(
                    "/api/reviews", json={"pr_url": f"https://github.com/owner/repo/pull/{suffix}"}
                )
                assert response.status_code == 202
                ids.append(response.json()["review_id"])
            for url in (
                "https://evil.test/owner/repo/pull/1",
                "https://github.com/owner/repo/pull/1?token=secret",
            ):
                response = await client.post("/api/reviews", json={"pr_url": url})
                assert response.status_code == 422
            assert (
                await client.post(
                    "/api/reviews",
                    json={"pr_url": "https://github.com/a/b/pull/1", "model": "other"},
                )
            ).status_code == 422
            first = (await client.get("/api/reviews?limit=1&status=queued")).json()
            second = (
                await client.get(
                    f"/api/reviews?limit=1&status=queued&offset={first['next_offset']}"
                )
            ).json()
            assert [first["items"][0]["id"], second["items"][0]["id"]] == list(reversed(ids))
            assert second["next_offset"] is None
            assert (await client.get("/api/reviews?status=failed")).json()["items"] == []
            assert (await client.get("/api/reviews?limit=101")).status_code == 422
        async with factory() as session:
            rows = list(
                await session.scalars(select(Review).where(Review.id.in_([UUID(x) for x in ids])))
            )
            assert len(rows) == 2 and all(row.model == settings.llm_model for row in rows)
            assert any(row.pr_url == "https://github.com/owner/repo/pull/1" for row in rows)
            jobs = list(
                await session.scalars(select(Job).where(Job.review_id.in_([UUID(x) for x in ids])))
            )
            assert len(jobs) == 2 and all(
                job.kind == "start" and job.status == "queued" for job in jobs
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([UUID(x) for x in ids])))
        await engine.dispose()
