"""Snapshot acquisition foundation with fake GitHub and a fenced PostgreSQL checkpoint."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, func, select, update

from app.config import Settings
from app.db.models import Job, Review, ReviewEvent, ReviewFile
from app.db.session import create_engine, create_session_factory
from app.graph.acquisition import build_acquisition_graph
from app.graph.fenced_checkpointer import fenced_checkpointer
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budget_ledger import BudgetLedger
from app.services.budgets import BudgetLimits
from app.services.changed_files import ChangedFile
from app.services.job_leases import JobLeaseService, LeaseLostError
from app.services.review_acquisition import AcquisitionConflict, persist_review_inputs
from app.services.snapshots import PullRequestSnapshot


@pytest.mark.asyncio
async def test_acquisition_graph_fences_capture_and_replay(settings: Settings) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        row = await (await conn.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    base, merge, head = "a" * 40, "b" * 40, "c" * 40
    repo = {"id": 1, "name": "repo", "owner": {"login": "owner"}, "private": False}
    metadata = {
        "number": 1,
        "changed_files": 1,
        "base": {"sha": base, "repo": repo},
        "head": {"sha": head, "repo": repo},
    }
    file_data = {
        "filename": "src/a.py",
        "status": "modified",
        "sha": "d" * 40,
        "additions": 1,
        "deletions": 1,
        "patch": "@@ -1 +1 @@\n-old\n+new",
    }
    requests: list[str] = []

    async def fake(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if "/compare/" in request.url.path:
            return httpx.Response(
                200, json={"base_commit": {"sha": base}, "merge_base_commit": {"sha": merge}}
            )
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=[file_data])
        return httpx.Response(200, json=metadata)

    limits = BudgetLimits(
        max_context_files=2,
        max_file_bytes=100,
        max_context_bytes=200,
        max_context_rounds=1,
        max_tool_calls=15,
        max_model_calls=2,
        max_input_tokens_per_call=10,
        max_total_tokens_per_review=30,
        model_context_tokens=20,
        active_milliseconds=60_000,
    )
    try:
        async with factory.begin() as session:
            session.add(Review(id=review_id, pr_url="https://github.com/owner/repo/pull/1"))
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        lease = await leases.claim("acquisition-test", 60)
        assert lease is not None and lease.review_id == review_id
        ledger = BudgetLedger(limits, leases, lease)
        await ledger.start_active()
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            async with fenced_checkpointer(url, lease) as checkpointer:
                graph = build_acquisition_graph(
                    settings=settings,
                    http_client=client,
                    leases=leases,
                    lease=lease,
                    dispatch=BudgetedDispatch(ledger, leases, lease),
                    checkpointer=checkpointer,
                )
                config = {"configurable": {"thread_id": str(review_id)}}
                first = await graph.ainvoke({"review_id": str(review_id)}, config)
                assert len(first["file_ids"]) == 2
                second = await graph.ainvoke({"review_id": str(review_id)}, config)
                assert second["file_ids"] == first["file_ids"]
                checkpoint = await graph.aget_state(config)
                assert "patch" not in str(checkpoint.values)
        await ledger.stop_active()
        async with factory() as session:
            review = await session.get(Review, review_id)
            assert review is not None and review.snapshot_data is not None
            assert (review.base_sha, review.merge_base_sha, review.head_sha) == (base, merge, head)
            snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
            rows = list(
                await session.scalars(select(ReviewFile).where(ReviewFile.review_id == review_id))
            )
            assert {row.side for row in rows} == {"LEFT", "RIGHT"}
            assert all(row.file_data is not None for row in rows)
            count = await session.scalar(
                select(func.count())
                .select_from(ReviewEvent)
                .where(ReviewEvent.review_id == review_id, ReviewEvent.type == "snapshot_captured")
            )
            assert count == 1
            assert review.usage is not None and review.usage["budget"]["tool_calls"] == 12
        changed = ChangedFile.model_validate({**file_data, "additions": 2})
        with pytest.raises(AcquisitionConflict):
            await persist_review_inputs(leases, lease, snapshot, (changed,))
        async with factory.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.id == lease.job_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        with pytest.raises(LeaseLostError):
            await persist_review_inputs(
                leases, lease, snapshot, (ChangedFile.model_validate(file_data),)
            )
        assert len(requests) == 12 and all("api.github.com" in url for url in requests)
    finally:
        async with AsyncPostgresSaver.from_conn_string(url) as cleanup:
            await cleanup.adelete_thread(str(review_id))
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
