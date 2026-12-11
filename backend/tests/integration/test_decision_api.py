"""Save-local decision API using an isolated PostgreSQL test database."""

from __future__ import annotations

import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete, select

from app.config import Settings
from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.main import create_app


@pytest.mark.asyncio
async def test_decision_api_deduplicates_and_never_accepts_publication(settings: Settings) -> None:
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
    review_id = uuid4()
    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id,
                    pr_url="https://github.com/a/b/pull/1",
                    status="awaiting_approval",
                    draft_revision=4,
                )
            )
        body = {"action": "save", "draft_revision": 4, "finding_ids": [], "idempotency_key": "key"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            path = f"/api/reviews/{review_id}/decision"
            first = await client.post(path, json=body)
            assert first.status_code == 202
            second = await client.post(path, json=body)
            assert second.status_code == 202 and second.json() == first.json()
            assert (await client.post(path, json={**body, "action": "publish"})).status_code == 403
            assert (await client.post(path, json={**body, "draft_revision": 3})).status_code == 409
            assert (
                await client.post(path, json={**body, "content": "untrusted"})
            ).status_code == 422
            assert (
                await client.post(f"/api/reviews/{uuid4()}/decision", json=body)
            ).status_code == 404
        async with factory() as session:
            assert (
                len(list(await session.scalars(select(Job).where(Job.review_id == review_id)))) == 1
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
