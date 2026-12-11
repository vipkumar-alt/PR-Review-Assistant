"""Transactional decision creation, replay, and optimistic concurrency."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import delete, select

from app.db.models import Decision, Finding, Job, Review
from app.db.session import create_engine, create_session_factory
from app.services.decisions import DecisionConflictError, save_local_decision


@pytest.mark.asyncio
async def test_concurrent_decisions_are_idempotent_and_freeze_saved_content() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        result = await (await connection.execute("SELECT current_database()")).fetchone()
        if not result or not result[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    review_id = uuid4()
    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id,
                    pr_url="https://github.com/a/b/pull/1",
                    status="awaiting_approval",
                    draft_revision=1,
                    head_sha="abc",
                )
            )
            await session.flush()
            session.add(
                Finding(
                    review_id=review_id,
                    stable_id="finding-1",
                    draft_revision=1,
                    original={"title": "original"},
                    current={"title": "edited"},
                    severity="high",
                    category="correctness",
                    location={},
                    evidence=[],
                    disposition="accepted",
                )
            )
        kwargs = {
            "review_id": review_id,
            "draft_revision": 1,
            "finding_ids": ["finding-1"],
            "idempotency_key": "same-key",
        }
        first, second = await asyncio.gather(
            save_local_decision(factory, **kwargs), save_local_decision(factory, **kwargs)
        )
        assert first == second
        async with factory() as session:
            decision = await session.get(Decision, first)
            assert decision is not None
            assert decision.frozen_content["findings"] == [{"title": "edited"}]
            assert decision.snapshot["head_sha"] == "abc"
            jobs = list(await session.scalars(select(Job).where(Job.review_id == review_id)))
            assert len(jobs) == 1 and jobs[0].action_key == f"decision:{first}"
        with pytest.raises(DecisionConflictError):
            await save_local_decision(
                factory,
                review_id=review_id,
                draft_revision=1,
                finding_ids=[],
                idempotency_key="same-key",
            )
        with pytest.raises(DecisionConflictError):
            await save_local_decision(
                factory,
                review_id=review_id,
                draft_revision=2,
                finding_ids=[],
                idempotency_key="another-key",
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
