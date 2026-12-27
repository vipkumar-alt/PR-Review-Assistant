"""Internal, lease-fenced publication orchestration; not registered for execution."""

from __future__ import annotations

import hashlib
import hmac
import json
from uuid import UUID

import httpx

from app.config import Settings
from app.db.events import append_event
from app.db.models import Decision, Job, PublicationAttempt, Review
from app.integrations.github_publication import CommentPayload, submit_comment_once
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budgets import BudgetExceeded
from app.services.cancellation import CancellationRequested
from app.services.github import parse_pull_request_url
from app.services.job_leases import JobLease, JobLeaseService
from app.services.publication_guard import preflight_publication
from app.services.publication_intents import (
    PublicationIntentConflict,
    mark_publication_started,
    mark_publication_unknown,
    prepare_publication_intent,
)


async def submit_frozen_publication(
    settings: Settings,
    leases: JobLeaseService,
    lease: JobLease,
    dispatch: BudgetedDispatch,
    http_client: httpx.AsyncClient,
) -> str:
    """Submit one frozen review and store its outcome; never retry an uncertain write.

    Not registered with the worker or exposed via API. A crash after recording
    the possible send is recovered as unknown, including before dispatch.
    """
    intent_id = await prepare_publication_intent(leases, lease)
    preflight = await preflight_publication(settings, leases, lease, dispatch, http_client)
    async with leases.fenced_transaction(lease) as session:
        attempt = await session.get(PublicationAttempt, intent_id)
        decision = None if attempt is None else await session.get(Decision, attempt.decision_id)
        if attempt is None or decision is None:
            raise PublicationIntentConflict("publication attempt is unavailable")
        payload = CommentPayload.model_validate(decision.frozen_content["payload"])
        if payload.commit_id != preflight.snapshot.head_sha:
            raise PublicationIntentConflict("publication snapshot changed")
    await mark_publication_started(settings, leases, lease, intent_id, preflight)
    try:
        await dispatch.before_github_attempt()
        timeout = await dispatch.remaining_seconds()
        async with leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            attempt = await session.get(PublicationAttempt, intent_id)
            if review is None or review.cancellation_requested or review.deletion_requested:
                raise CancellationRequested("review cancellation requested")
            digest = hashlib.sha256(
                json.dumps(
                    payload.model_dump(exclude_none=True),
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if (
                attempt is None
                or attempt.review_id != review.id
                or attempt.status != "sending"
                or review.publication_status != "publishing"
                or not hmac.compare_digest(attempt.payload_hash, digest)
            ):
                raise PublicationIntentConflict("publication payload changed")
    except (CancellationRequested, BudgetExceeded, TimeoutError):
        await mark_publication_unknown(leases, lease, intent_id)
        return "unknown"
    if settings.github_token is None:
        raise PublicationIntentConflict("GitHub token is missing")
    result = await submit_comment_once(
        http_client,
        identity=parse_pull_request_url(preflight.pr_url),
        token=settings.github_token,
        payload=payload,
        expected_author_id=preflight.author_id,
        timeout_seconds=min(15, timeout),
    )
    if result.status == "unknown":
        await mark_publication_unknown(leases, lease, intent_id)
        return "unknown"
    await _record_result(
        leases,
        lease,
        intent_id,
        result.status,
        result.review_id,
        result.review_url,
        result.reason,
    )
    return result.status


async def _record_result(
    leases: JobLeaseService,
    lease: JobLease,
    intent_id: UUID,
    status: str,
    review_id: int | None,
    review_url: str | None,
    reason: str | None,
) -> None:
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        job = await session.get(Job, lease.job_id)
        attempt = await session.get(PublicationAttempt, intent_id)
        if (
            review is None
            or job is None
            or job.kind != "publish"
            or attempt is None
            or attempt.review_id != review.id
            or job.action_key != f"decision:{attempt.decision_id}"
            or attempt.status != "sending"
            or review.publication_status != "publishing"
        ):
            raise PublicationIntentConflict("publication state changed")
        if status == "accepted" and review_id is not None and review_url is not None:
            attempt.status = "published"
            attempt.github_review_id = str(review_id)
            attempt.github_url = review_url
            attempt.error = None
            review.publication_status = "published"
            event, stage, data = (
                "publication_published",
                "published",
                {
                    "github_review_id": review_id,
                    "github_url": review_url,
                },
            )
        elif status == "rejected":
            attempt.status = "failed"
            attempt.error = reason or "github_rejected"
            review.publication_status = "failed"
            event, stage, data = "publication_failed", "failed", {"reason": "github_rejected"}
        else:
            raise PublicationIntentConflict("invalid publication result")
        await append_event(
            session, review_id=review.id, event_type=event, stage=stage, payload=data
        )
