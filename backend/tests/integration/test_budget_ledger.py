"""Budget reservations persist and remain fenced across lease recovery."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import delete, update

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.graph.contracts import ReviewOutput
from app.integrations.fakes import ScriptedModelProvider
from app.integrations.model_provider import ModelRequest, ModelResponse, ModelUsage, ProviderMessage
from app.integrations.openai_provider import OpenAIModelProvider
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budget_ledger import BudgetLedger
from app.services.budgets import BudgetExceeded, BudgetLimits
from app.services.cancellation import CancellationRequested, request_cancellation
from app.services.job_leases import JobLeaseService, LeaseLostError


@pytest.mark.asyncio
async def test_budget_reservations_survive_reclaim_and_block_concurrent_overspend() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    limits = BudgetLimits(
        max_context_files=2,
        max_file_bytes=10,
        max_context_bytes=20,
        max_context_rounds=1,
        max_tool_calls=2,
        max_model_calls=2,
        max_input_tokens_per_call=10,
        max_total_tokens_per_review=15,
        model_context_tokens=15,
        active_milliseconds=1000,
    )
    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        first = await leases.claim("budget-first", 60)
        assert first is not None and first.review_id == review_id
        ledger = BudgetLedger(limits, leases, first)
        attempts = await asyncio.gather(
            ledger.reserve_model_attempt(input_tokens=10, output_tokens=5, reservation_id=uuid4()),
            ledger.reserve_model_attempt(input_tokens=10, output_tokens=5, reservation_id=uuid4()),
            return_exceptions=True,
        )
        assert sum(isinstance(item, BudgetExceeded) for item in attempts) == 1
        assert sum(not isinstance(item, BaseException) for item in attempts) == 1
        await ledger.reserve_tool_attempt()
        await ledger.reserve_initial_context_round()
        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.id == first.job_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        second = await leases.claim("budget-recovery", 60)
        assert second is not None and second.attempt == first.attempt + 1
        with pytest.raises(LeaseLostError):
            await ledger.reserve_tool_attempt()
        recovered = BudgetLedger(limits, leases, second)
        await recovered.reserve_initial_context_round()
        with pytest.raises(BudgetExceeded, match="context_rounds"):
            await recovered.reserve_context_round()
        with pytest.raises(BudgetExceeded, match="total_tokens"):
            await recovered.reserve_model_attempt(
                input_tokens=1, output_tokens=1, reservation_id=uuid4()
            )
        await recovered.reserve_tool_attempt()
        with pytest.raises(BudgetExceeded, match="tool_calls"):
            await recovered.reserve_tool_attempt()
        assert await request_cancellation(factory, review_id)
        with pytest.raises(CancellationRequested):
            await recovered.reserve_context_round()
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_active_clock_recovers_to_lease_boundary_and_pauses() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    limits = BudgetLimits(
        max_context_files=2,
        max_file_bytes=10,
        max_context_bytes=20,
        max_context_rounds=1,
        max_tool_calls=10,
        max_model_calls=2,
        max_input_tokens_per_call=10,
        max_total_tokens_per_review=30,
        model_context_tokens=15,
        active_milliseconds=100_000,
    )
    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        first = await leases.claim("clock-first", 60)
        assert first is not None and first.review_id == review_id
        ledger = BudgetLedger(limits, leases, first)
        await ledger.start_active()
        await leases.heartbeat(first, 60)
        async with factory.begin() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.usage is not None
            record = dict(review.usage)
            clock = dict(record["active_clock"])
            expiry = datetime.now(UTC) - timedelta(seconds=10)
            clock["since"] = (expiry - timedelta(seconds=3)).isoformat()
            clock["expires"] = expiry.isoformat()
            record["active_clock"] = clock
            review.usage = record
            await session.execute(
                update(Job).where(Job.id == first.job_id).values(lease_expires_at=expiry)
            )
        second = await leases.claim("clock-recovery", 60)
        assert second is not None and second.attempt == first.attempt + 1
        await leases.heartbeat(second, 60)
        recovered = BudgetLedger(limits, leases, second)
        with pytest.raises(ValueError, match="requires recovery"):
            await recovered.reserve_tool_attempt()
        await recovered.start_active()
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.usage is not None
            assert review.usage["budget"]["active_milliseconds"] == 3000
            assert review.usage["active_clock"]["attempt"] == second.attempt
        await recovered.stop_active()
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.usage is not None
            assert "active_clock" not in review.usage
            assert 3000 <= review.usage["budget"]["active_milliseconds"] < 5000
        await recovered.start_active()
        async with factory.begin() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.usage is not None
            record = dict(review.usage)
            clock = dict(record["active_clock"])
            clock["since"] = (datetime.now(UTC) - timedelta(seconds=101)).isoformat()
            record["active_clock"] = clock
            review.usage = record
        with pytest.raises(BudgetExceeded, match="time"):
            await recovered.reserve_tool_attempt()
        await recovered.stop_active()
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_guarded_dispatch_counts_failures_and_reuses_no_reservation() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    limits = BudgetLimits(
        max_context_files=2,
        max_file_bytes=10,
        max_context_bytes=20,
        max_context_rounds=1,
        max_tool_calls=2,
        max_model_calls=3,
        max_input_tokens_per_call=10,
        max_total_tokens_per_review=25,
        model_context_tokens=15,
        active_milliseconds=1000,
    )
    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/a/b/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        lease = await leases.claim("budget-dispatch", 60)
        assert lease is not None and lease.review_id == review_id
        ledger = BudgetLedger(limits, leases, lease)
        dispatch = BudgetedDispatch(ledger, leases, lease)
        request = ModelRequest(
            messages=(ProviderMessage(role="user", content="review"),),
            max_output_tokens=5,
            timeout_seconds=1,
        )
        response = ModelResponse(
            output=ReviewOutput(outcome="no_findings", findings=()),
            usage=ModelUsage(input_tokens=5, output_tokens=2, estimated=False),
        )
        model = ScriptedModelProvider([response])
        with pytest.raises(BudgetExceeded, match="input_tokens"):
            await dispatch.openai_model(cast(OpenAIModelProvider, model), request)
        assert (
            await dispatch.model(model, request, input_token_allowance=10)
        ).output == response.output
        async with factory() as session:
            row = await session.get(Review, review_id)
            assert row is not None and row.usage is not None
            assert row.usage["budget"]["committed_tokens"] == 7
            assert row.usage["budget"]["reservations"] == []
        with pytest.raises(RuntimeError, match="exhausted"):
            await dispatch.model(model, request, input_token_allowance=10)
        with pytest.raises(BudgetExceeded, match="total_tokens"):
            await dispatch.model(model, request, input_token_allowance=10)
        calls = 0

        async def operation() -> int:
            nonlocal calls
            calls += 1
            raise RuntimeError("fake failure")

        for _ in range(2):
            with pytest.raises(RuntimeError, match="fake failure"):
                await dispatch.tool(operation, timeout_seconds=1)
        with pytest.raises(BudgetExceeded, match="tool_calls"):
            await dispatch.tool(operation, timeout_seconds=1)
        assert calls == 2
        assert await request_cancellation(factory, review_id)
        with pytest.raises(CancellationRequested):
            await dispatch.before_github_attempt()
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
