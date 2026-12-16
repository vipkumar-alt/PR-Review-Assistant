"""Composed review graph against fake read-only integrations."""

import asyncio
import base64
import hashlib
import os
import socket
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, select, update

from app.db.models import Finding, Job, Review
from app.db.session import create_engine, create_session_factory
from app.graph.contracts import ReviewOutput
from app.integrations.fakes import ScriptedModelProvider
from app.integrations.model_provider import ModelResponse, ModelUsage, ValidatedModelProvider
from app.services.cancellation import request_cancellation
from app.services.decisions import save_local_decision
from app.services.finding_edits import FindingChanges, edit_finding
from app.services.graph_jobs import GraphJobHandler
from app.services.job_leases import JobLeaseService, LeaseLostError
from app.services.review_worker import review_handlers
from app.services.submission import submit_review
from app.services.worker_dispatch import dispatch_one


@asynccontextmanager
async def api_process(url):
    """Run a real local API process with explicit fake credentials and test database."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "DATABASE_URL": url.replace("postgresql://", "postgresql+psycopg://", 1),
        "CHECKPOINT_DATABASE_URL": url,
        "GROQ_API_KEY": "test-key",
        "LLM_MODEL": "fake",
        "FRONTEND_ORIGIN": "http://localhost:5173",
        "VITE_API_BASE_URL": "http://localhost:8000",
        "ENABLE_GITHUB_PUBLISH": "false",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
        cwd="/private/tmp",
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(100):
                if process.returncode is not None:
                    raise AssertionError("test API process exited during startup")
                try:
                    if (await client.get("/api/health/live")).status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("test API did not start")
            yield client
    finally:
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "clean",
        "provider_error",
        "budget_exhausted",
        "feedback_crash",
        "github_rate_limited",
        "github_permission",
        "unsupported",
        "invalid_output",
        "cancel_during_model",
    ],
)
async def test_composed_graph_retrieves_reviews_pauses_and_resumes(
    settings, monkeypatch, scenario
) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        row = await (await conn.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    settings = settings.model_copy(
        update={"model_context_tokens": 128000, "checkpoint_database_url": url}
    )
    if scenario == "budget_exhausted":
        settings = settings.model_copy(update={"max_input_tokens_per_call": 1})
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = await submit_review(factory, pr_url="https://github.com/a/b/pull/1", model="fake")
    base, merge, head, tree = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    content = b"def f():\n    return 1\n"
    blob = hashlib.sha1(
        f"blob {len(content)}\0".encode() + content, usedforsecurity=False
    ).hexdigest()
    repo = {"id": 1, "name": "b", "owner": {"login": "a"}, "private": False}

    async def fake_github(request):
        assert request.method == "GET" and request.url.host == "api.github.com"
        if scenario == "github_rate_limited":
            return httpx.Response(429)
        if scenario == "github_permission":
            return httpx.Response(403)
        path = request.url.path
        if "/compare/" in path:
            return httpx.Response(
                200, json={"base_commit": {"sha": base}, "merge_base_commit": {"sha": merge}}
            )
        if path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "README.md" if scenario == "unsupported" else "a.py",
                        "status": "added",
                        "sha": blob,
                        "additions": 2,
                        "deletions": 0,
                        "patch": "@@ -0,0 +1,2 @@\n+def f():\n+    return 1",
                    }
                ],
            )
        if "/git/commits/" in path:
            return httpx.Response(200, json={"sha": head, "tree": {"sha": tree}})
        if "/git/trees/" in path:
            return httpx.Response(
                200,
                json={
                    "sha": tree,
                    "truncated": False,
                    "tree": [
                        {
                            "path": "a.py",
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob,
                            "size": len(content),
                        }
                    ],
                },
            )
        if "/git/blobs/" in path:
            return httpx.Response(
                200,
                json={
                    "sha": blob,
                    "size": len(content),
                    "encoding": "base64",
                    "content": base64.b64encode(content).decode(),
                },
            )
        return httpx.Response(
            200,
            json={
                "number": 1,
                "changed_files": 1,
                "base": {"sha": base, "repo": repo},
                "head": {"sha": head, "repo": repo},
            },
        )

    model = ScriptedModelProvider(
        []
        if scenario in {"provider_error", "feedback_crash"}
        else [
            ModelResponse(
                output=ReviewOutput(outcome="no_findings", findings=()),
                usage=ModelUsage(input_tokens=10, output_tokens=5, estimated=False),
            )
        ]
    )

    async def invalid_response(request):
        return b'{"output": "untrusted invalid model response"}'

    if scenario == "invalid_output":
        model = ValidatedModelProvider(invalid_response)
    if scenario == "cancel_during_model":

        async def cancel_response(request):
            assert await request_cancellation(factory, review_id)
            return (
                b'{"output":{"outcome":"no_findings","findings":[]},'
                b'"usage":{"input_tokens":10,"output_tokens":5,"estimated":false}}'
            )

        model = ValidatedModelProvider(cancel_response)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_github)) as client:
            handlers = review_handlers(settings, factory, leases, client, model)

            async def run_job(kind):
                return await dispatch_one(
                    engine,
                    leases,
                    {kind: handlers[kind]},
                    owner="composed-test",
                    lease_seconds=30,
                    heartbeat_seconds=1,
                )

            if scenario in {
                "provider_error",
                "budget_exhausted",
                "github_rate_limited",
                "github_permission",
                "unsupported",
                "invalid_output",
                "cancel_during_model",
            }:
                assert await run_job("start")
                async with factory() as session:
                    review = await session.get(Review, review_id)
                    expected_status = (
                        "unsupported"
                        if scenario == "unsupported"
                        else ("cancelled" if scenario == "cancel_during_model" else "failed")
                    )
                    assert review is not None and review.status == expected_status
                    expected = {
                        "provider_error": "model_error",
                        "invalid_output": "model_error",
                        "unsupported": "unsupported_scope",
                        "cancel_during_model": None,
                    }.get(scenario, scenario)
                    assert review.error == expected and review.draft_revision == 0
                    if scenario == "budget_exhausted":
                        assert review.usage["failure_budget_kind"] == "input_tokens"
                    if scenario == "invalid_output":
                        assert review.usage["failure_provider_kind"] == "invalid_response"
                assert not await run_job("start")
                return

            if scenario == "feedback_crash":
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(Path(__file__).parent.parent / "fixtures" / "crash_feedback_worker.py"),
                    url,
                    str(review_id),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                    raise
                assert process.returncode == 24, (stdout.decode(), stderr.decode())
                async with factory() as session:
                    provisional = list(
                        await session.scalars(
                            select(Finding).where(
                                Finding.review_id == review_id, Finding.draft_revision == 0
                            )
                        )
                    )
                    assert (
                        len(provisional) == 1
                        and provisional[0].original["title"] == "Supported finding"
                    )
            else:
                with monkeypatch.context() as patch:
                    patch.setattr(
                        GraphJobHandler,
                        "_reconcile",
                        AsyncMock(side_effect=LeaseLostError("simulated crash")),
                    )
                    with pytest.raises(LeaseLostError, match="simulated crash"):
                        await run_job("start")
            async with factory.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.review_id == review_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
                )
            assert await run_job("start")
            async with factory() as session:
                review = await session.get(Review, review_id)
                assert review is not None and review.status == "awaiting_approval"
                assert review.draft_revision == 1
                assert review.usage["budget"]["model_calls"] == (
                    3 if scenario == "feedback_crash" else 1
                )
                assert "active_clock" not in review.usage
                if scenario == "feedback_crash":
                    assert review.coverage["validation_feedback"]["partial"] is True
                    findings = list(
                        await session.scalars(select(Finding).where(Finding.review_id == review_id))
                    )
                    assert len(findings) == 1 and findings[0].draft_revision == 1
                    assert findings[0].original["title"] == "Supported finding"
            revision = 1
            selected = []
            if scenario == "feedback_crash":
                selected = [findings[0].stable_id]
                revision = await edit_finding(
                    factory,
                    review_id=review_id,
                    finding_id=selected[0],
                    expected_revision=1,
                    disposition="edited",
                    changes=FindingChanges(title="User edited"),
                )
                assert revision == 2
            if scenario == "feedback_crash":
                payload = {
                    "action": "save",
                    "draft_revision": revision,
                    "finding_ids": selected,
                    "idempotency_key": str(uuid4()),
                }
                async with api_process(url) as api:
                    response = await api.post(f"/api/reviews/{review_id}/decision", json=payload)
                    assert response.status_code == 202
                    decision = UUID(response.json()["decision_id"])
                async with api_process(url) as restarted_api:
                    snapshot_response = await restarted_api.get(f"/api/reviews/{review_id}")
                    assert snapshot_response.status_code == 200
                    assert snapshot_response.json()["decision_recorded"] is True
                    repeated = await restarted_api.post(
                        f"/api/reviews/{review_id}/decision", json=payload
                    )
                    assert repeated.status_code == 202 and repeated.json()["decision_id"] == str(
                        decision
                    )
            else:
                decision = await save_local_decision(
                    factory,
                    review_id=review_id,
                    draft_revision=revision,
                    finding_ids=selected,
                    idempotency_key=str(uuid4()),
                )
            if scenario == "feedback_crash":
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(Path(__file__).parent.parent / "fixtures" / "crash_resume_worker.py"),
                    url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                    raise
                assert process.returncode == 23, (stdout.decode(), stderr.decode())
                async with factory.begin() as session:
                    await session.execute(
                        update(Job)
                        .where(Job.review_id == review_id, Job.kind == "resume")
                        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
                    )
            assert await run_job("resume")
            async with factory() as session:
                review = await session.get(Review, review_id)
                assert review is not None and review.status == "completed"
                assert "active_clock" not in review.usage
            async with AsyncPostgresSaver.from_conn_string(url) as saver:
                state = await saver.aget({"configurable": {"thread_id": str(review_id)}})
                assert state is not None and state["channel_values"]["decision_id"] == str(decision)
    finally:
        async with AsyncPostgresSaver.from_conn_string(url) as saver:
            await saver.adelete_thread(str(review_id))
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
