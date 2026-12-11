"""Reconcile a leased review with a checkpoint observation supplied by its graph."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from app.db.events import append_event
from app.db.models import Decision, Review
from app.services.job_leases import JobLease, JobLeaseService


@dataclass(frozen=True)
class CheckpointObservation:
    """Minimal graph state needed for safe application status reconciliation."""

    exists: bool
    interrupted: bool
    finished: bool


async def reconcile_checkpoint(
    leases: JobLeaseService, lease: JobLease, observation: CheckpointObservation
) -> str | None:
    """Restore interrupted/completed status under the current job lease.

    A missing checkpoint or a non-interrupted in-progress graph is not enough
    evidence to change status. Completion requires a persisted save decision.
    The caller must obtain the observation while holding the thread execution lock.
    """
    if not observation.exists:
        return None
    if observation.interrupted and observation.finished:
        raise ValueError("a checkpoint cannot be both interrupted and finished")
    async with leases.fenced_transaction(lease) as session:
        review = await session.scalar(
            select(Review).where(Review.id == lease.review_id).with_for_update()
        )
        if review is None or review.cancellation_requested or review.deletion_requested:
            return None
        if review.status in {"completed", "failed", "cancelled", "unsupported", "stale"}:
            return None
        target: str | None = None
        if observation.interrupted:
            target = "awaiting_approval"
        elif observation.finished:
            decision = await session.scalar(
                select(Decision.id).where(
                    Decision.review_id == review.id,
                    Decision.draft_revision == review.draft_revision,
                    Decision.action == "save",
                )
            )
            if decision is not None:
                target = "completed"
        if target is not None and review.status != target:
            review.status = target
            await append_event(
                session,
                review_id=review.id,
                event_type="status_changed",
                stage=target,
                payload={"status": target},
            )
        return target
