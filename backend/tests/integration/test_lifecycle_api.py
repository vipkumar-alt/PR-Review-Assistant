"""Exercise cancellation and deletion through the API on a test database."""

from __future__ import annotations

import os

import httpx
import psycopg
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import Review
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.services.submission import submit_review


@pytest.mark.asyncio
async def test_cancel_and_delete_review_api(settings: Settings) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    settings.checkpoint_database_url = url
    app = create_app(settings)
    app.state.database_engine = engine
    review_id = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            result = await client.post(
                f"/api/reviews/{review_id}/cancel", headers={"Origin": "http://localhost:5173"}
            )
            assert result.status_code == 202
            async with factory() as session:
                assert (
                    await session.scalar(select(Review.status).where(Review.id == review_id))
                    == "cancelled"
                )
            result = await client.delete(
                f"/api/reviews/{review_id}", headers={"Origin": "http://localhost:5173"}
            )
            assert result.status_code == 204
            assert (await client.delete(f"/api/reviews/{review_id}")).status_code == 404
    finally:
        # Cleanup only this test's generated review if the API assertion failed.
        async with factory.begin() as session:
            review = await session.get(Review, review_id)
            if review is not None:
                await session.delete(review)
        await engine.dispose()
