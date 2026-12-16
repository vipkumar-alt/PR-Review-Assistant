"""Recovery skips an expired worker that still holds its review lock."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import delete, select, text

from app.db.models import Decision, Job, PublicationAttempt, Review
from app.db.session import create_engine, create_session_factory
from app.services.publication_recovery import recover_abandoned_publication


@pytest.mark.asyncio
async def test_recovery_skips_locked_review_and_recovers_another() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    review_ids = [uuid4(), uuid4()]
    try:
        async with factory.begin() as session:
            for index, review_id in enumerate(review_ids):
                decision_id, attempt_id = uuid4(), uuid4()
                session.add(
                    Review(
                        id=review_id,
                        pr_url="https://github.com/a/b/pull/1",
                        status="running",
                        publication_status="publishing",
                        created_at=datetime.now(UTC) + timedelta(seconds=index),
                    )
                )
                await session.flush()
                session.add(
                    Decision(
                        id=decision_id,
                        review_id=review_id,
                        draft_revision=1,
                        action="publish",
                        frozen_content={},
                        snapshot={},
                        payload_hash="a" * 64,
                        idempotency_key="test",
                    )
                )
                await session.flush()
                session.add(
                    PublicationAttempt(
                        id=attempt_id,
                        review_id=review_id,
                        decision_id=decision_id,
                        payload_hash="a" * 64,
                        marker=str(attempt_id),
                        status="sending",
                    )
                )
                session.add(
                    Job(
                        review_id=review_id,
                        kind="publish",
                        status="running",
                        action_key=f"decision:{decision_id}",
                        lease_owner="old",
                        attempts=1,
                        lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
                    )
                )
        async with engine.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(
                text("SELECT pg_advisory_lock(hashtextextended(:review_id, 0))"),
                {"review_id": str(review_ids[0])},
            )
            try:
                assert await recover_abandoned_publication(factory)
                async with factory() as session:
                    rows = await session.execute(
                        select(Review.id, Review.publication_status).where(
                            Review.id.in_(review_ids)
                        )
                    )
                    statuses = dict(rows.all())
                    assert statuses == {review_ids[0]: "publishing", review_ids[1]: "unknown"}
                    assert await session.scalar(
                        select(Job.id).where(
                            Job.review_id == review_ids[1],
                            Job.kind == "reconcile",
                            Job.status == "queued",
                        )
                    )
            finally:
                await connection.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:review_id, 0))"),
                    {"review_id": str(review_ids[0])},
                )
        assert await recover_abandoned_publication(factory)
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_(review_ids)))
        await engine.dispose()
