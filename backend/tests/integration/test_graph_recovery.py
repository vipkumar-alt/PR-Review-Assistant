"""Minimal test graph exercising checkpoint interrupt/restart/resume only."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import TypedDict
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import delete, select, update

from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory
from app.graph.fenced_checkpointer import fenced_checkpointer
from app.services.decisions import save_local_decision
from app.services.job_leases import JobLease, JobLeaseService
from app.services.reconciliation import CheckpointObservation, reconcile_checkpoint
from app.services.submission import submit_review
from app.services.worker_dispatch import dispatch_one


class GraphState(TypedDict, total=False):
    decision: str


def approval(_: GraphState) -> dict[str, str]:
    """Test-only pause node; pre-interrupt work has no side effects."""
    decision = interrupt("save the draft?")
    return {"decision": decision}


@pytest.mark.asyncio
async def test_interrupt_crash_reconciliation_and_decision_resume() -> None:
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
    review_id = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    config = {"configurable": {"thread_id": str(review_id)}}
    try:
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            builder = StateGraph(GraphState)
            builder.add_node("approval", approval)
            builder.add_edge(START, "approval")
            builder.add_edge("approval", END)

            async def crash_after_checkpoint(lease: JobLease) -> None:
                assert lease.review_id == review_id
                async with fenced_checkpointer(url, lease) as guarded:
                    await builder.compile(checkpointer=guarded).ainvoke({}, config)
                raise RuntimeError("simulated crash after interrupt checkpoint")

            with pytest.raises(RuntimeError, match="simulated crash"):
                await dispatch_one(
                    engine,
                    leases,
                    {"start": crash_after_checkpoint},
                    owner="first",
                    lease_seconds=30,
                    heartbeat_seconds=1,
                )
            async with factory.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.review_id == review_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
                )

            async def recover(lease: JobLease) -> None:
                async with AsyncPostgresSaver.from_conn_string(url) as reopened:
                    state = await builder.compile(checkpointer=reopened).aget_state(config)
                assert state.tasks and state.tasks[0].interrupts
                observation = CheckpointObservation(
                    exists=bool(state.values or state.next), interrupted=True, finished=False
                )
                assert await reconcile_checkpoint(leases, lease, observation) == "awaiting_approval"

            assert await dispatch_one(
                engine,
                leases,
                {"start": recover},
                owner="restart",
                lease_seconds=30,
                heartbeat_seconds=1,
            )
            decision_id = await save_local_decision(
                factory,
                review_id=review_id,
                draft_revision=0,
                finding_ids=[],
                idempotency_key=str(uuid4()),
            )

            async def resume_and_crash(lease: JobLease) -> None:
                assert lease.kind == "resume"
                async with fenced_checkpointer(url, lease) as guarded:
                    result = await builder.compile(checkpointer=guarded).ainvoke(
                        Command(resume=str(decision_id)), config
                    )
                assert result["decision"] == str(decision_id)
                raise RuntimeError("simulated crash after resumed checkpoint")

            with pytest.raises(RuntimeError, match="simulated crash after resumed checkpoint"):
                await dispatch_one(
                    engine,
                    leases,
                    {"resume": resume_and_crash},
                    owner="resume",
                    lease_seconds=30,
                    heartbeat_seconds=1,
                )
            async with factory.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.review_id == review_id, Job.kind == "resume")
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
                )

            async def recover_finished(lease: JobLease) -> None:
                async with AsyncPostgresSaver.from_conn_string(url) as reopened:
                    state = await builder.compile(checkpointer=reopened).aget_state(config)
                assert not state.next
                assert state.values["decision"] == str(decision_id)
                assert (
                    await reconcile_checkpoint(
                        leases,
                        lease,
                        CheckpointObservation(exists=True, interrupted=False, finished=True),
                    )
                    == "completed"
                )

            assert await dispatch_one(
                engine,
                leases,
                {"resume": recover_finished},
                owner="resume-restart",
                lease_seconds=30,
                heartbeat_seconds=1,
            )
            async with factory() as session:
                assert (
                    await session.scalar(select(Review.status).where(Review.id == review_id))
                    == "completed"
                )
                jobs = list(await session.scalars(select(Job).where(Job.review_id == review_id)))
                assert len(jobs) == 2 and all(job.status == "completed" for job in jobs)
            await saver.adelete_thread(str(review_id))
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
