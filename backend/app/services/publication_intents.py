"""Durable publication intent transitions; this module performs no HTTP writes."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.config import Settings
from app.db.events import append_event
from app.db.models import Decision, Job, PublicationAttempt, Review
from app.services.cancellation import CancellationRequested
from app.services.job_leases import JobLease, JobLeaseService
from app.services.publication_guard import PublicationPreflight, validate_decision_in_session


class PublicationIntentConflict(ValueError):
    """The publication attempt is absent, changed or already started."""


async def prepare_publication_intent(leases: JobLeaseService, lease: JobLease) -> UUID:
    """Create a replay-safe intent after local validation, without sending anything."""
    async with leases.fenced_transaction(lease) as session:
        await validate_decision_in_session(session, lease)
        review = await session.get(Review, lease.review_id)
        job = await session.get(Job, lease.job_id)
        if (
            review is None
            or review.cancellation_requested
            or review.deletion_requested
            or review.publication_status != "pending"
            or job is None
            or job.kind != "publish"
            or not job.action_key.startswith("decision:")
        ):
            raise PublicationIntentConflict("publication is not eligible")
        try:
            decision_id = UUID(job.action_key.removeprefix("decision:"))
        except ValueError:
            raise PublicationIntentConflict("invalid decision reference") from None
        decision = await session.get(Decision, decision_id)
        if (
            decision is None
            or decision.review_id != review.id
            or decision.action != "publish"
            or decision.draft_revision != review.draft_revision
        ):
            raise PublicationIntentConflict("decision does not match the draft")
        marker = f"<!-- pr-review-assistant:{review.id}:{decision.id} -->"
        payload = decision.frozen_content.get("payload")
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("body"), str)
            or marker not in payload["body"]
        ):
            raise PublicationIntentConflict("frozen payload has no matching marker")
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        if not hmac.compare_digest(digest, decision.payload_hash):
            raise PublicationIntentConflict("frozen payload changed")
        existing = await session.scalar(
            select(PublicationAttempt).where(PublicationAttempt.decision_id == decision.id)
        )
        if existing is not None:
            if (
                existing.review_id != review.id
                or existing.marker != marker
                or existing.payload_hash != digest
                or existing.status != "prepared"
            ):
                raise PublicationIntentConflict("publication has already started or changed")
            return existing.id
        intent_id = uuid4()
        session.add(
            PublicationAttempt(
                id=intent_id,
                review_id=review.id,
                decision_id=decision.id,
                payload_hash=digest,
                marker=marker,
                status="prepared",
            )
        )
        await append_event(
            session,
            review_id=review.id,
            event_type="publication_prepared",
            stage="awaiting_approval",
            payload={},
        )
        return intent_id


async def mark_publication_started(
    settings: Settings,
    leases: JobLeaseService,
    lease: JobLease,
    intent_id: UUID,
    preflight: PublicationPreflight,
) -> None:
    """Record possible dispatch before a future write; repeated starts are forbidden.

    The required preflight expires quickly and does not prove write permission.
    A future sender must still handle races and ambiguous delivery after it.
    """
    if (
        not settings.enable_github_publish
        or settings.github_token is None
        or not settings.github_token.get_secret_value().strip()
    ):
        raise PublicationIntentConflict("publication is disabled or token is missing")
    if (
        preflight.review_id != lease.review_id
        or preflight.job_id != lease.job_id
        or preflight.lease_attempt != lease.attempt
        or time.monotonic() > preflight.expires_at
        or type(preflight.author_id) is not int
        or not 1 <= preflight.author_id <= 2**63 - 1
        or not hmac.compare_digest(
            preflight.token_digest,
            hashlib.sha256(settings.github_token.get_secret_value().encode()).digest(),
        )
    ):
        raise PublicationIntentConflict("publication preflight is missing, stale or mismatched")
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        job = await session.get(Job, lease.job_id)
        attempt = await session.get(PublicationAttempt, intent_id)
        if review is None or review.cancellation_requested or review.deletion_requested:
            raise CancellationRequested("review cancellation requested")
        if (
            job is None
            or job.kind != "publish"
            or attempt is None
            or attempt.review_id != review.id
            or job.action_key != f"decision:{attempt.decision_id}"
            or attempt.status != "prepared"
            or review.publication_status != "pending"
        ):
            raise PublicationIntentConflict("publication cannot be started again")
        decision = await session.get(Decision, attempt.decision_id)
        if (
            decision is None
            or decision.action != "publish"
            or decision.review_id != review.id
            or decision.draft_revision != review.draft_revision
            or decision.payload_hash != attempt.payload_hash
        ):
            raise PublicationIntentConflict("frozen decision changed")
        snapshot, pr_url = await validate_decision_in_session(session, lease)
        if (
            snapshot != preflight.snapshot
            or pr_url != preflight.pr_url
            or time.monotonic() > preflight.expires_at
        ):
            raise PublicationIntentConflict("publication preflight is stale")
        attempt.status = "sending"
        attempt.request_started_at = func.clock_timestamp()
        attempt.github_author_id = preflight.author_id
        review.publication_status = "publishing"
        await append_event(
            session,
            review_id=review.id,
            event_type="publication_started",
            stage="publishing",
            payload={},
        )


async def mark_publication_unknown(
    leases: JobLeaseService, lease: JobLease, intent_id: UUID
) -> None:
    """Conservatively retain an uncertain send, even when cancellation was requested."""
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
        ):
            raise PublicationIntentConflict("publication attempt is unavailable")
        if attempt.status == "unknown" and review.publication_status == "unknown":
            return
        if attempt.status != "sending" or review.publication_status != "publishing":
            raise PublicationIntentConflict("publication was not started")
        attempt.status = "unknown"
        attempt.error = "delivery_unknown"
        review.publication_status = "unknown"
        session.add(
            Job(
                review_id=review.id,
                kind="reconcile",
                status="queued",
                action_key=f"reconcile:{attempt.id}",
            )
        )
        await append_event(
            session,
            review_id=review.id,
            event_type="publication_unknown",
            stage="unknown",
            payload={"reason": "delivery_unknown"},
        )
