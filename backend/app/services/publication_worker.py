"""Publication job adapter; not registered in the production worker."""

from __future__ import annotations

import sys
from uuid import UUID

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db.events import append_event
from app.db.models import Job, PublicationAttempt, Review
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budget_ledger import BudgetLedger
from app.services.budgets import BudgetExceeded, BudgetLimits
from app.services.cancellation import CancellationRequested
from app.services.github import GitHubReadError
from app.services.job_leases import JobLease, JobLeaseService, LeaseLostError
from app.services.publication_guard import PublicationGuardError, StalePublicationError
from app.services.publication_intents import PublicationIntentConflict
from app.services.publication_sender import submit_frozen_publication
from app.services.worker_dispatch import JobHandler


def publication_handler(
    settings: Settings, leases: JobLeaseService, http_client: httpx.AsyncClient
) -> JobHandler:
    """Build an inert adapter with bounded execution and sanitized pre-send failure."""
    limits = BudgetLimits.from_settings(settings)

    async def handle(lease: JobLease) -> None:
        if lease.kind != "publish":
            raise ValueError("invalid publication job")
        ledger = BudgetLedger(limits, leases, lease)
        dispatch = BudgetedDispatch(ledger, leases, lease)
        await ledger.start_active()
        try:
            try:
                await submit_frozen_publication(settings, leases, lease, dispatch, http_client)
            except StalePublicationError:
                await _fail_before_send(leases, lease, "stale_snapshot", stale=True)
            except (
                PublicationGuardError,
                PublicationIntentConflict,
                GitHubReadError,
                BudgetExceeded,
                TimeoutError,
            ):
                await _fail_before_send(leases, lease, "preflight_failed", stale=False)
        finally:
            in_flight_failure = sys.exc_info()[0] is not None
            try:
                await ledger.stop_active()
            except LeaseLostError:
                if not in_flight_failure:
                    raise

    return handle


async def _fail_before_send(
    leases: JobLeaseService, lease: JobLease, reason: str, *, stale: bool
) -> None:
    """Do not finalize a job once a send might have begun; leave it for recovery."""
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        job = await session.get(Job, lease.job_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        if job is None or job.kind != "publish" or review.publication_status != "pending":
            raise PublicationIntentConflict("publication may already have started")
        try:
            if not job.action_key.startswith("decision:"):
                raise ValueError
            decision_id = UUID(job.action_key.removeprefix("decision:"))
        except ValueError:
            raise PublicationIntentConflict("invalid publication job") from None
        attempt = await session.scalar(
            select(PublicationAttempt).where(
                PublicationAttempt.review_id == review.id,
                PublicationAttempt.decision_id == decision_id,
            )
        )
        if attempt is not None:
            if attempt.status != "prepared":
                raise PublicationIntentConflict("publication may already have started")
            attempt.status = "failed"
            attempt.error = reason
        review.publication_status = "failed"
        if stale:
            review.status = "stale"
        await append_event(
            session,
            review_id=review.id,
            event_type="publication_failed",
            stage="stale" if stale else "failed",
            payload={"reason": reason},
        )
