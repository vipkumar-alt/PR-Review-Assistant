"""Finding edits use immutable evidence and optimistic draft revisions."""

import asyncio
import hashlib
import os
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update

from app.db.models import (
    Decision,
    Finding,
    Job,
    PublicationAttempt,
    RetrievedRange,
    Review,
    ReviewFile,
    SourceCache,
)
from app.db.session import create_engine, create_session_factory
from app.graph.contracts import CandidateFinding, EvidenceReference, SourceLocation
from app.main import create_app
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budget_ledger import BudgetLedger
from app.services.budgets import BudgetExceeded, BudgetLimits
from app.services.cancellation import CancellationRequested, request_cancellation
from app.services.changed_files import ChangedFile
from app.services.deletion import DeletionConflictError, delete_local_review
from app.services.job_leases import JobLeaseService, LeaseLostError
from app.services.publication_decisions import (
    PublicationDecisionConflict,
    PublicationDisabled,
    freeze_publication_decision,
)
from app.services.publication_guard import PublicationGuardError, preflight_publication
from app.services.publication_intents import (
    PublicationIntentConflict,
    mark_publication_started,
    mark_publication_unknown,
    prepare_publication_intent,
)
from app.services.publication_reconciliation import (
    ReconciliationConflict,
    reconcile_unknown_publication,
    reconciliation_handler,
)
from app.services.publication_recovery import recover_abandoned_publication
from app.services.publication_sender import submit_frozen_publication
from app.services.publication_worker import publication_handler
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.worker_dispatch import dispatch_one


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "local",
        "publish_foundation",
        "publish_conflict",
        "publish_intent",
        "publish_recovery",
        "publish_exhaust",
        "send_accepted",
        "send_timeout",
        "send_rejected",
        "send_cancel",
        "send_cancel_after_start",
        "send_lease_lost_after_start",
        "send_cancel_inflight",
        "send_budget_after_start",
        "worker_accepted",
        "worker_stale",
        "worker_timeout",
        "worker_rejected",
        "worker_permission",
    ],
)
async def test_edit_concurrency_and_frozen_decision(settings, mode, monkeypatch) -> None:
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
    content = "x = 1\n"
    data_bytes = content.encode()
    content_hash = hashlib.sha256(data_bytes).hexdigest()
    blob = hashlib.sha1(
        f"blob {len(data_bytes)}\0".encode() + data_bytes, usedforsecurity=False
    ).hexdigest()
    repo = RepositorySnapshot(id=1, owner="a", name="b")
    capture = PullRequestSnapshot(
        pull_number=1,
        base_repository=repo,
        head_repository=repo,
        base_sha="b" * 40,
        merge_base_sha="c" * 40,
        head_sha="a" * 40,
        changed_files=1,
    )
    file = ChangedFile(
        filename="a.py",
        status="added",
        sha=blob,
        additions=1,
        deletions=0,
        patch="@@ -0,0 +1 @@\n+x = 1",
    )
    location = SourceLocation(
        repository_id=1, revision="a" * 40, path="a.py", side="RIGHT", start_line=1, end_line=1
    )
    finding = CandidateFinding(
        category="correctness",
        severity="high",
        title="Original",
        explanation="Explanation",
        failure_scenario="Failure",
        suggested_fix="Fix",
        confidence="medium",
        confidence_rationale="Source",
        location=location,
        evidence=(EvidenceReference(source=location, content_sha256=content_hash),),
    )
    data = finding.model_dump(mode="json")
    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id,
                    pr_url="https://github.com/a/b/pull/1",
                    status="awaiting_approval",
                    draft_revision=1,
                    base_sha=capture.base_sha,
                    merge_base_sha=capture.merge_base_sha,
                    head_sha=capture.head_sha,
                    snapshot_data=capture.model_dump(mode="json"),
                    repo_identity="a/b",
                    pr_number=1,
                )
            )
            await session.flush()
            session.add_all(
                [
                    ReviewFile(
                        review_id=review_id,
                        path="a.py",
                        side="RIGHT",
                        revision=capture.head_sha,
                        status="added",
                        file_data=file.model_dump(mode="json"),
                    ),
                    SourceCache(
                        review_id=review_id,
                        source_repo="1",
                        sha=capture.head_sha,
                        path="a.py",
                        content=content,
                        content_hash=content_hash,
                        byte_count=len(data_bytes),
                    ),
                    RetrievedRange(
                        review_id=review_id,
                        source_repo="1",
                        revision=capture.head_sha,
                        path="a.py",
                        start_line=1,
                        end_line=1,
                        content_hash=content_hash,
                    ),
                ]
            )
            for stable_id in ("first", "second"):
                session.add(
                    Finding(
                        review_id=review_id,
                        stable_id=stable_id,
                        draft_revision=1,
                        original=data,
                        current=data,
                        severity="high",
                        category="correctness",
                        location=data["location"],
                        evidence=data["evidence"],
                        disposition="pending",
                    )
                )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            path = f"/api/reviews/{review_id}/findings/first"
            first, second = await asyncio.gather(
                *[
                    client.patch(
                        path,
                        json={
                            "draft_revision": 1,
                            "disposition": "edited",
                            "changes": {"title": title, "severity": "medium"},
                        },
                    )
                    for title in ("Edit one", "Edit two")
                ]
            )
            assert sorted((first.status_code, second.status_code)) == [200, 409]
            assert (
                await client.patch(
                    path,
                    json={
                        "draft_revision": 2,
                        "disposition": "edited",
                        "changes": {"location": {"path": "invented.py"}},
                    },
                )
            ).status_code == 422
            snapshot = (await client.get(f"/api/reviews/{review_id}")).json()
            assert snapshot["draft_revision"] == 2 and len(snapshot["findings"]) == 2
            updated = next(item for item in snapshot["findings"] if item["stable_id"] == "first")
            assert updated["original"]["title"] == "Original"
            assert updated["original"]["severity"] == "high"
            assert updated["current"]["title"] in {"Edit one", "Edit two"}
            assert updated["current"]["severity"] == "medium"
            assert updated["current"]["location"] == data["location"]
            preview_request = {
                "draft_revision": 2,
                "finding_ids": ["first"],
                "preview_id": str(uuid4()),
            }
            preview = await client.post(
                f"/api/reviews/{review_id}/publication-preview", json=preview_request
            )
            assert preview.status_code == 200
            preview_data = preview.json()
            assert preview_data["payload"]["event"] == "COMMENT"
            assert preview_data["payload"]["commit_id"] == capture.head_sha
            assert preview_data["payload"]["comments"][0]["path"] == "a.py"
            assert preview_data["payload"]["comments"][0]["line"] == 1
            assert preview_data["snapshot"]["head_sha"] == capture.head_sha
            repeated = await client.post(
                f"/api/reviews/{review_id}/publication-preview", json=preview_request
            )
            assert repeated.json() == preview_data
            assert (
                await client.post(
                    f"/api/reviews/{review_id}/publication-preview",
                    json={**preview_request, "finding_ids": ["second"]},
                )
            ).status_code == 409
            assert (
                await client.post(
                    f"/api/reviews/{review_id}/publication-preview",
                    json={**preview_request, "finding_ids": []},
                )
            ).status_code == 422
            if mode in {
                "publish_foundation",
                "publish_conflict",
                "publish_intent",
                "publish_recovery",
                "publish_exhaust",
                "send_accepted",
                "send_timeout",
                "send_rejected",
                "send_cancel",
                "send_cancel_after_start",
                "send_lease_lost_after_start",
                "send_cancel_inflight",
                "send_budget_after_start",
                "worker_accepted",
                "worker_stale",
                "worker_timeout",
                "worker_rejected",
                "worker_permission",
            }:
                args = {
                    "review_id": review_id,
                    "draft_revision": 2,
                    "finding_ids": ["first"],
                    "preview_id": UUID(preview_request["preview_id"]),
                    "confirmation_sha256": preview_data["confirmation_sha256"],
                    "idempotency_key": "publish-key",
                    "confirmed": True,
                    "publication_enabled": True,
                }
                with pytest.raises(PublicationDisabled):
                    await freeze_publication_decision(
                        factory, **{**args, "publication_enabled": False}
                    )
                with pytest.raises(PublicationDecisionConflict):
                    await freeze_publication_decision(
                        factory, **{**args, "confirmation_sha256": "0" * 64}
                    )
                with pytest.raises(PublicationDecisionConflict):
                    await freeze_publication_decision(factory, **{**args, "confirmed": False})
                with pytest.raises(PublicationDecisionConflict):
                    await freeze_publication_decision(factory, **{**args, "draft_revision": 1})
                async with factory() as session:
                    assert (
                        await session.scalar(
                            select(Decision.id).where(Decision.review_id == review_id)
                        )
                        is None
                    )
                    assert (
                        await session.scalar(select(Job.id).where(Job.review_id == review_id))
                        is None
                    )
                if mode == "publish_conflict":
                    results = await asyncio.gather(
                        *[
                            freeze_publication_decision(factory, **{**args, "idempotency_key": key})
                            for key in ("first-key", "second-key")
                        ],
                        return_exceptions=True,
                    )
                    assert sum(isinstance(value, UUID) for value in results) == 1
                    assert (
                        sum(isinstance(value, PublicationDecisionConflict) for value in results)
                        == 1
                    )
                    async with factory() as session:
                        jobs = list(
                            await session.scalars(select(Job).where(Job.review_id == review_id))
                        )
                        assert len(jobs) == 1 and jobs[0].kind == "publish"
                    return
                first_decision, second_decision = await asyncio.gather(
                    *[freeze_publication_decision(factory, **args) for _ in range(2)]
                )
                assert first_decision == second_decision == args["preview_id"]
                with pytest.raises(PublicationDecisionConflict):
                    await freeze_publication_decision(
                        factory, **{**args, "confirmation_sha256": "f" * 64}
                    )
                async with factory() as session:
                    decision_row = await session.get(Decision, first_decision)
                    assert decision_row is not None and decision_row.action == "publish"
                    assert decision_row.frozen_content["payload"] == preview_data["payload"]
                    jobs = list(
                        await session.scalars(select(Job).where(Job.review_id == review_id))
                    )
                    assert (
                        len(jobs) == 1 and jobs[0].kind == "publish" and jobs[0].status == "queued"
                    )
                assert (
                    await JobLeaseService(factory).claim(
                        "test-worker", 30, kinds=frozenset({"start", "resume"})
                    )
                    is None
                )
                assert (
                    await client.post(
                        f"/api/reviews/{review_id}/decision",
                        json={
                            "action": "publish",
                            "draft_revision": 2,
                            "finding_ids": ["first"],
                            "idempotency_key": "another-key",
                        },
                    )
                ).status_code == 403
                leases = JobLeaseService(factory)
                lease = await leases.claim("preflight-test", 30, kinds=frozenset({"publish"}))
                assert lease is not None and lease.review_id == review_id
                guard_settings = settings.model_copy(
                    update={
                        "enable_github_publish": True,
                        "github_token": SecretStr("fake-token"),
                        "model_context_tokens": 128000,
                        "max_tool_calls": 100,
                    }
                )
                ledger = BudgetLedger(BudgetLimits.from_settings(guard_settings), leases, lease)
                dispatch = BudgetedDispatch(ledger, leases, lease)
                requests = []
                moved = False
                moved_merge = False
                cancel_during_read = False
                reconciled_body = None

                async def fake_github(request):
                    nonlocal cancel_during_read, reconciled_body
                    assert request.url.host == "api.github.com"
                    if request.method == "POST":
                        assert mode in {
                            "send_accepted",
                            "send_timeout",
                            "send_rejected",
                            "send_cancel_inflight",
                            "worker_accepted",
                            "worker_timeout",
                            "worker_rejected",
                        }
                        assert request.url.path == "/repos/a/b/pulls/1/reviews"
                        requests.append("POST")
                        if mode in {"send_timeout", "worker_timeout"}:
                            reconciled_body = preview_data["payload"]["body"]
                            raise httpx.ReadTimeout("simulated accepted response lost")
                        if mode in {"send_rejected", "worker_rejected"}:
                            return httpx.Response(403)
                        if mode == "send_cancel_inflight":
                            assert await request_cancellation(factory, review_id)
                        return httpx.Response(
                            201,
                            json={
                                "id": 123,
                                "user": {"id": 42},
                                "state": "COMMENTED",
                                "commit_id": capture.head_sha,
                                "body": preview_data["payload"]["body"],
                                "html_url": "https://github.com/a/b/pull/1#pullrequestreview-123",
                            },
                        )
                    assert request.method == "GET"
                    requests.append(request.url.path)
                    if request.url.path == "/repos/a/b/pulls/1/reviews":
                        return httpx.Response(
                            200,
                            json=[]
                            if reconciled_body is None
                            else [
                                {
                                    "id": 123,
                                    "user": {"id": 42},
                                    "state": "COMMENTED",
                                    "commit_id": capture.head_sha,
                                    "body": reconciled_body,
                                    "html_url": "https://github.com/a/b/pull/1#pullrequestreview-123",
                                }
                            ],
                        )
                    if cancel_during_read:
                        cancel_during_read = False
                        assert await request_cancellation(factory, review_id)
                    if request.url.path == "/user":
                        if mode == "worker_permission" and len(requests) > 4:
                            return httpx.Response(403)
                        return httpx.Response(200, json={"id": 42})
                    if "/compare/" in request.url.path:
                        return httpx.Response(
                            200,
                            json={
                                "base_commit": {"sha": capture.base_sha},
                                "merge_base_commit": {
                                    "sha": "e" * 40 if moved_merge else capture.merge_base_sha
                                },
                            },
                        )
                    repo_data = {"id": 1, "name": "b", "owner": {"login": "a"}, "private": False}
                    return httpx.Response(
                        200,
                        json={
                            "number": 1,
                            "changed_files": 1,
                            "base": {"sha": capture.base_sha, "repo": repo_data},
                            "head": {
                                "sha": "d" * 40 if moved else capture.head_sha,
                                "repo": repo_data,
                            },
                        },
                    )

                await ledger.start_active()
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(fake_github)
                ) as github_client:
                    with pytest.raises(PublicationGuardError, match="disabled"):
                        await preflight_publication(
                            settings, leases, lease, dispatch, github_client
                        )
                    missing_token = guard_settings.model_copy(update={"github_token": None})
                    with pytest.raises(PublicationGuardError, match="token"):
                        await preflight_publication(
                            missing_token, leases, lease, dispatch, github_client
                        )
                    assert not requests
                    receipt = await preflight_publication(
                        guard_settings, leases, lease, dispatch, github_client
                    )
                    assert len(requests) == 4 and receipt.author_id == 42
                    if mode in {
                        "worker_accepted",
                        "worker_stale",
                        "worker_timeout",
                        "worker_rejected",
                        "worker_permission",
                    }:
                        moved = mode == "worker_stale"
                        await ledger.stop_active()
                        async with factory.begin() as session:
                            await session.execute(
                                update(Job)
                                .where(Job.id == lease.job_id)
                                .values(
                                    lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)
                                )
                            )
                        handlers = {
                            "publish": publication_handler(guard_settings, leases, github_client)
                        }
                        assert await dispatch_one(
                            engine,
                            leases,
                            handlers,
                            owner="publish-test",
                            lease_seconds=30,
                            heartbeat_seconds=5,
                        )
                        async with factory() as session:
                            review = await session.get(Review, review_id)
                            job = await session.get(Job, lease.job_id)
                            expected = {
                                "worker_accepted": "published",
                                "worker_stale": "failed",
                                "worker_timeout": "unknown",
                                "worker_rejected": "failed",
                                "worker_permission": "failed",
                            }[mode]
                            assert (
                                review.publication_status == expected and job.status == "completed"
                            )
                            if mode in {"worker_stale", "worker_permission"}:
                                assert "POST" not in requests
                                if mode == "worker_stale":
                                    assert review.status == "stale"
                            else:
                                assert requests.count("POST") == 1
                        assert not await dispatch_one(
                            engine,
                            leases,
                            handlers,
                            owner="publish-test",
                            lease_seconds=30,
                            heartbeat_seconds=5,
                        )
                        return
                    if mode in {
                        "send_cancel_after_start",
                        "send_lease_lost_after_start",
                        "send_budget_after_start",
                    }:
                        original_start = mark_publication_started

                        async def start_then_interrupt(*args):
                            await original_start(*args)
                            if mode == "send_cancel_after_start":
                                assert await request_cancellation(factory, review_id)
                            elif mode == "send_budget_after_start":

                                async def exhausted():
                                    raise BudgetExceeded("tool_calls")

                                monkeypatch.setattr(dispatch, "before_github_attempt", exhausted)
                            else:
                                async with factory.begin() as session:
                                    await session.execute(
                                        update(Job)
                                        .where(Job.id == lease.job_id)
                                        .values(
                                            lease_expires_at=func.clock_timestamp()
                                            - timedelta(seconds=1)
                                        )
                                    )

                        monkeypatch.setattr(
                            "app.services.publication_sender.mark_publication_started",
                            start_then_interrupt,
                        )
                        if mode in {"send_cancel_after_start", "send_budget_after_start"}:
                            assert (
                                await submit_frozen_publication(
                                    guard_settings, leases, lease, dispatch, github_client
                                )
                                == "unknown"
                            )
                            await ledger.stop_active()
                        else:
                            with pytest.raises(LeaseLostError):
                                await submit_frozen_publication(
                                    guard_settings, leases, lease, dispatch, github_client
                                )
                            assert await recover_abandoned_publication(factory)
                        assert "POST" not in requests
                        async with factory() as session:
                            attempt = await session.scalar(
                                select(PublicationAttempt).where(
                                    PublicationAttempt.review_id == review_id
                                )
                            )
                            assert attempt.status == "unknown"
                            assert await session.scalar(
                                select(Job.id).where(
                                    Job.review_id == review_id,
                                    Job.kind == "reconcile",
                                    Job.status == "queued",
                                )
                            )
                        return
                    if mode == "send_cancel":
                        cancel_during_read = True
                        with pytest.raises(CancellationRequested):
                            await submit_frozen_publication(
                                guard_settings, leases, lease, dispatch, github_client
                            )
                        assert "POST" not in requests
                        async with factory() as session:
                            attempt = await session.scalar(
                                select(PublicationAttempt).where(
                                    PublicationAttempt.review_id == review_id
                                )
                            )
                            assert attempt.status == "prepared"
                        await ledger.stop_active()
                        return
                    if mode in {
                        "send_accepted",
                        "send_timeout",
                        "send_rejected",
                        "send_cancel_inflight",
                    }:
                        result = await submit_frozen_publication(
                            guard_settings, leases, lease, dispatch, github_client
                        )
                        assert (
                            result
                            == {
                                "send_accepted": "accepted",
                                "send_timeout": "unknown",
                                "send_rejected": "rejected",
                                "send_cancel_inflight": "accepted",
                            }[mode]
                        )
                        assert requests.count("POST") == 1
                        async with factory() as session:
                            attempt = await session.scalar(
                                select(PublicationAttempt).where(
                                    PublicationAttempt.review_id == review_id
                                )
                            )
                            review = await session.get(Review, review_id)
                            expected_status = {
                                "send_accepted": "published",
                                "send_timeout": "unknown",
                                "send_rejected": "failed",
                                "send_cancel_inflight": "published",
                            }[mode]
                            assert attempt.status == review.publication_status == expected_status
                            if mode in {"send_accepted", "send_cancel_inflight"}:
                                assert attempt.github_review_id == "123"
                            if mode == "send_timeout":
                                assert await session.scalar(
                                    select(Job.id).where(
                                        Job.review_id == review_id,
                                        Job.kind == "reconcile",
                                        Job.status == "queued",
                                    )
                                )
                        with pytest.raises((PublicationIntentConflict, PublicationGuardError)):
                            await submit_frozen_publication(
                                guard_settings, leases, lease, dispatch, github_client
                            )
                        assert requests.count("POST") == 1
                        await ledger.stop_active()
                        if mode == "send_timeout":
                            async with factory.begin() as session:
                                await session.execute(
                                    update(Job)
                                    .where(Job.id == lease.job_id)
                                    .values(
                                        lease_expires_at=func.clock_timestamp()
                                        - timedelta(seconds=1)
                                    )
                                )
                            handlers = {
                                "reconcile": reconciliation_handler(
                                    guard_settings, leases, github_client
                                )
                            }
                            assert await dispatch_one(
                                engine,
                                leases,
                                handlers,
                                owner="timeout-recovery",
                                lease_seconds=30,
                                heartbeat_seconds=5,
                            )
                            async with factory() as session:
                                attempt = await session.scalar(
                                    select(PublicationAttempt).where(
                                        PublicationAttempt.review_id == review_id
                                    )
                                )
                                assert (
                                    attempt.status == "published"
                                    and attempt.github_review_id == "123"
                                )
                            assert requests.count("POST") == 1
                        return
                    if mode in {"publish_intent", "publish_recovery", "publish_exhaust"}:
                        intent = await prepare_publication_intent(leases, lease)
                        assert await prepare_publication_intent(leases, lease) == intent
                        with pytest.raises(PublicationIntentConflict):
                            await mark_publication_unknown(leases, lease, intent)
                        with pytest.raises(PublicationIntentConflict):
                            await mark_publication_started(settings, leases, lease, intent, receipt)
                        with pytest.raises(PublicationIntentConflict, match="preflight"):
                            await mark_publication_started(
                                guard_settings,
                                leases,
                                lease,
                                intent,
                                replace(receipt, lease_attempt=receipt.lease_attempt + 1),
                            )
                        with pytest.raises(PublicationIntentConflict, match="preflight"):
                            await mark_publication_started(
                                guard_settings,
                                leases,
                                lease,
                                intent,
                                replace(receipt, expires_at=0),
                            )
                        with pytest.raises(PublicationIntentConflict, match="preflight"):
                            await mark_publication_started(
                                guard_settings.model_copy(
                                    update={"github_token": SecretStr("other")}
                                ),
                                leases,
                                lease,
                                intent,
                                receipt,
                            )
                        await mark_publication_started(
                            guard_settings, leases, lease, intent, receipt
                        )
                        assert not await recover_abandoned_publication(factory)
                        with pytest.raises(PublicationIntentConflict):
                            await mark_publication_started(
                                guard_settings, leases, lease, intent, receipt
                            )
                        await ledger.stop_active()
                        async with factory.begin() as session:
                            await session.execute(
                                update(Job)
                                .where(Job.id == lease.job_id)
                                .values(
                                    lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)
                                )
                            )
                        with pytest.raises(LeaseLostError):
                            await mark_publication_unknown(leases, lease, intent)
                        if mode in {"publish_recovery", "publish_exhaust"}:
                            assert await request_cancellation(factory, review_id)
                            async with engine.connect() as lock_connection:
                                await lock_connection.execution_options(
                                    isolation_level="AUTOCOMMIT"
                                )
                                await lock_connection.execute(
                                    text(
                                        "SELECT pg_advisory_lock(hashtextextended(:review_id, 0))"
                                    ),
                                    {"review_id": str(review_id)},
                                )
                                assert not await recover_abandoned_publication(factory)
                                await lock_connection.execute(
                                    text(
                                        "SELECT pg_advisory_unlock(hashtextextended(:review_id, 0))"
                                    ),
                                    {"review_id": str(review_id)},
                                )
                            assert await recover_abandoned_publication(factory)
                            assert not await recover_abandoned_publication(factory)
                            async with factory() as session:
                                attempt = await session.get(PublicationAttempt, intent)
                                old_job = await session.get(Job, lease.job_id)
                                assert attempt.status == "unknown" and old_job.status == "failed"
                            handlers = {
                                "reconcile": reconciliation_handler(
                                    guard_settings, leases, github_client
                                )
                            }
                            assert await dispatch_one(
                                engine,
                                leases,
                                handlers,
                                owner="recovery-worker",
                                lease_seconds=30,
                                heartbeat_seconds=5,
                            )
                            async with factory() as session:
                                review = await session.get(Review, review_id)
                                assert review.publication_status == "unknown"
                                job = await session.scalar(
                                    select(Job).where(
                                        Job.review_id == review_id, Job.kind == "reconcile"
                                    )
                                )
                                assert job.status == "queued" and job.attempts == 1
                                job_id = job.id
                                attempt = await session.get(PublicationAttempt, intent)
                                decision = await session.get(Decision, attempt.decision_id)
                                body = decision.frozen_content["payload"]["body"]
                                resolution = {
                                    "payload_sha256": attempt.payload_hash,
                                    "head_sha": capture.head_sha,
                                    "confirmed_verified_not_published": True,
                                }
                            resolve_url = (
                                f"/api/reviews/{review_id}/publication-attempts/{intent}/resolve"
                            )
                            if mode == "publish_exhaust":
                                assert (
                                    await client.post(resolve_url, json=resolution)
                                ).status_code == 409
                                snapshot = (await client.get(f"/api/reviews/{review_id}")).json()
                                assert (
                                    snapshot["publication_attempts"][0]["resolution_available"]
                                    is False
                                )
                            assert not await dispatch_one(
                                engine,
                                leases,
                                handlers,
                                owner="recovery-worker",
                                lease_seconds=30,
                                heartbeat_seconds=5,
                            )
                            async with factory.begin() as session:
                                job = await session.get(Job, job_id)
                                job.not_before = func.clock_timestamp() - timedelta(seconds=1)
                            if mode == "publish_recovery":
                                reconciled_body = body
                            assert await dispatch_one(
                                engine,
                                leases,
                                handlers,
                                owner="recovery-worker",
                                lease_seconds=30,
                                heartbeat_seconds=5,
                            )
                            async with factory() as session:
                                job = await session.get(Job, job_id)
                                assert job.attempts == 2
                                assert job.status == (
                                    "completed" if mode == "publish_recovery" else "queued"
                                )
                            if mode == "publish_exhaust":
                                async with factory.begin() as session:
                                    job = await session.get(Job, job_id)
                                    job.not_before = func.clock_timestamp() - timedelta(seconds=1)
                                assert await dispatch_one(
                                    engine,
                                    leases,
                                    handlers,
                                    owner="recovery-worker",
                                    lease_seconds=30,
                                    heartbeat_seconds=5,
                                )
                                async with factory() as session:
                                    job = await session.get(Job, job_id)
                                    review = await session.get(Review, review_id)
                                    assert job.status == "completed" and job.attempts == 3
                                    assert review.publication_status == "unknown"
                                snapshot = (await client.get(f"/api/reviews/{review_id}")).json()
                                assert (
                                    snapshot["publication_attempts"][0]["resolution_available"]
                                    is True
                                )
                                assert (
                                    await client.post(
                                        resolve_url,
                                        json={
                                            **resolution,
                                            "confirmed_verified_not_published": False,
                                        },
                                    )
                                ).status_code == 422
                                assert (
                                    await client.post(
                                        resolve_url,
                                        json={**resolution, "confirmed_verified_not_published": 1},
                                    )
                                ).status_code == 422
                                assert (
                                    await client.post(
                                        resolve_url, json={**resolution, "payload_sha256": "0" * 64}
                                    )
                                ).status_code == 409
                                answers = await asyncio.gather(
                                    *[client.post(resolve_url, json=resolution) for _ in range(2)]
                                )
                                assert [response.status_code for response in answers] == [204, 204]
                                snapshot = (await client.get(f"/api/reviews/{review_id}")).json()
                                assert snapshot["publication_status"] == "failed"
                                assert (
                                    snapshot["publication_attempts"][0]["resolution"]
                                    == "operator_attested_not_published"
                                )
                            else:
                                async with factory() as session:
                                    review = await session.get(Review, review_id)
                                    assert review.publication_status == "published"
                                assert (
                                    await client.post(resolve_url, json=resolution)
                                ).status_code == 409
                            assert not await dispatch_one(
                                engine,
                                leases,
                                handlers,
                                owner="recovery-worker",
                                lease_seconds=30,
                                heartbeat_seconds=5,
                            )
                            return
                        replacement = await leases.claim(
                            "preflight-recovery", 30, kinds=frozenset({"publish"})
                        )
                        assert replacement is not None and replacement.attempt > lease.attempt
                        await mark_publication_unknown(leases, replacement, intent)
                        assert await request_cancellation(factory, review_id)
                        await mark_publication_unknown(leases, replacement, intent)
                        async with factory() as session:
                            attempt = await session.get(PublicationAttempt, intent)
                            review = await session.get(Review, review_id)
                            assert (
                                attempt is not None
                                and attempt.status == "unknown"
                                and attempt.request_started_at is not None
                            )
                            assert review is not None and review.publication_status == "unknown"
                            assert attempt.github_author_id == 42
                        with pytest.raises(DeletionConflictError):
                            await delete_local_review(
                                engine, factory, review_id=review_id, checkpoint_url=url
                            )
                        result = await reconcile_unknown_publication(
                            guard_settings, leases, replacement, intent, github_client
                        )
                        assert result.status == "unresolved"
                        request_count = len(requests)
                        limited = guard_settings.model_copy(update={"max_tool_calls": 1})
                        assert (
                            await reconcile_unknown_publication(
                                limited, leases, replacement, intent, github_client
                            )
                        ).status == "unresolved"
                        assert len(requests) == request_count
                        async with factory() as session:
                            attempt = await session.get(PublicationAttempt, intent)
                            review = await session.get(Review, review_id)
                            decision = await session.get(Decision, attempt.decision_id)
                            assert review.publication_status == "unknown"
                            reconciled_body = decision.frozen_content["payload"]["body"]
                        async with factory.begin() as session:
                            attempt = await session.get(PublicationAttempt, intent)
                            attempt.payload_hash = "0" * 64
                        with pytest.raises(ReconciliationConflict):
                            await reconcile_unknown_publication(
                                guard_settings, leases, replacement, intent, github_client
                            )
                        assert len(requests) == request_count
                        async with factory.begin() as session:
                            attempt = await session.get(PublicationAttempt, intent)
                            decision = await session.get(Decision, attempt.decision_id)
                            attempt.payload_hash = decision.payload_hash
                        async with factory.begin() as session:
                            await session.execute(
                                update(Job)
                                .where(Job.id == replacement.job_id)
                                .values(
                                    lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)
                                )
                            )
                        handlers = {
                            "reconcile": reconciliation_handler(
                                guard_settings, leases, github_client
                            )
                        }
                        assert await dispatch_one(
                            engine,
                            leases,
                            handlers,
                            owner="reconciliation-worker",
                            lease_seconds=30,
                            heartbeat_seconds=5,
                        )
                        async with factory() as session:
                            attempt = await session.get(PublicationAttempt, intent)
                            review = await session.get(Review, review_id)
                            assert attempt.status == review.publication_status == "published"
                            assert attempt.github_review_id == "123"
                            job = await session.scalar(
                                select(Job).where(
                                    Job.review_id == review_id, Job.kind == "reconcile"
                                )
                            )
                            assert job.status == "completed"
                        assert not await dispatch_one(
                            engine,
                            leases,
                            handlers,
                            owner="reconciliation-worker",
                            lease_seconds=30,
                            heartbeat_seconds=5,
                        )
                        return
                    moved = True
                    with pytest.raises(PublicationGuardError, match="stale"):
                        await preflight_publication(
                            guard_settings, leases, lease, dispatch, github_client
                        )
                    moved = False
                    moved_merge = True
                    with pytest.raises(PublicationGuardError, match="stale"):
                        await preflight_publication(
                            guard_settings, leases, lease, dispatch, github_client
                        )
                    moved_merge = False
                    async with factory.begin() as session:
                        stored = await session.get(Decision, first_decision)
                        assert stored is not None
                        original_frozen = dict(stored.frozen_content)
                        stored.frozen_content = {**original_frozen, "payload": {"event": "APPROVE"}}
                    with pytest.raises(PublicationGuardError, match="payload"):
                        await preflight_publication(
                            guard_settings, leases, lease, dispatch, github_client
                        )
                    async with factory.begin() as session:
                        stored = await session.get(Decision, first_decision)
                        assert stored is not None
                        stored.frozen_content = original_frozen
                    async with factory.begin() as session:
                        await session.execute(
                            update(SourceCache)
                            .where(SourceCache.review_id == review_id)
                            .values(content="tampered")
                        )
                    with pytest.raises(PublicationGuardError, match="evidence"):
                        await preflight_publication(
                            guard_settings, leases, lease, dispatch, github_client
                        )
                    async with factory.begin() as session:
                        await session.execute(
                            update(SourceCache)
                            .where(SourceCache.review_id == review_id)
                            .values(content=content)
                        )
                    previous_count = len(requests)
                    cancel_during_read = True
                    with pytest.raises(CancellationRequested):
                        await preflight_publication(
                            guard_settings, leases, lease, dispatch, github_client
                        )
                    assert len(requests) == previous_count + 1
                await ledger.stop_active()
                return
            duplicate_edit = await client.patch(
                path,
                json={
                    "draft_revision": 2,
                    "disposition": "edited",
                    "changes": {"title": "Original"},
                },
            )
            assert (
                duplicate_edit.status_code == 409
                and "duplicates" in duplicate_edit.json()["detail"]
            )
            async with factory.begin() as session:
                await session.execute(
                    update(SourceCache)
                    .where(SourceCache.review_id == review_id)
                    .values(content="tampered")
                )
            rejected = await client.patch(
                path, json={"draft_revision": 2, "disposition": "accepted"}
            )
            assert rejected.status_code == 409 and "evidence" in rejected.json()["detail"]
            assert (
                await client.post(
                    f"/api/reviews/{review_id}/publication-preview", json=preview_request
                )
            ).status_code == 409
            dismissed = await client.patch(
                f"/api/reviews/{review_id}/findings/second",
                json={"draft_revision": 2, "disposition": "dismissed"},
            )
            assert dismissed.status_code == 200 and dismissed.json()["draft_revision"] == 3
            async with factory.begin() as session:
                await session.execute(
                    update(SourceCache)
                    .where(SourceCache.review_id == review_id)
                    .values(content=content)
                )
            after_dismissal = (await client.get(f"/api/reviews/{review_id}")).json()
            dismissed_finding = next(
                item for item in after_dismissal["findings"] if item["stable_id"] == "second"
            )
            assert dismissed_finding["disposition"] == "dismissed"
            assert (
                await client.post(
                    f"/api/reviews/{review_id}/publication-preview",
                    json={
                        **preview_request,
                        "draft_revision": 3,
                        "finding_ids": ["second"],
                        "preview_id": str(uuid4()),
                    },
                )
            ).status_code == 409
            response = await client.post(
                f"/api/reviews/{review_id}/decision",
                json={
                    "action": "save",
                    "draft_revision": 3,
                    "finding_ids": ["first"],
                    "idempotency_key": "test-decision",
                },
            )
            assert response.status_code == 202
            duplicate = await client.post(
                f"/api/reviews/{review_id}/decision",
                json={
                    "action": "save",
                    "draft_revision": 3,
                    "finding_ids": ["first"],
                    "idempotency_key": "test-decision",
                },
            )
            assert duplicate.status_code == 202 and duplicate.json() == response.json()
            assert (
                await client.patch(path, json={"draft_revision": 3, "disposition": "dismissed"})
            ).status_code == 409
            assert (await client.get(f"/api/reviews/{review_id}")).json()[
                "decision_recorded"
            ] is True
        restarted_app = create_app(settings)
        restarted_app.state.database_engine = engine
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted_app), base_url="http://testserver"
        ) as client:
            assert (await client.get(f"/api/reviews/{review_id}")).json()[
                "decision_recorded"
            ] is True
        async with factory() as session:
            decision = await session.scalar(select(Decision).where(Decision.review_id == review_id))
            assert decision is not None and decision.frozen_content["selected_ids"] == ["first"]
            assert decision.frozen_content["findings"][0]["title"] == updated["current"]["title"]
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
