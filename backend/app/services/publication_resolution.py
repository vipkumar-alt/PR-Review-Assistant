"""Operator-attested closure of an uncertain publication, without GitHub writes."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Job, PublicationAttempt, Review


class ResolutionNotFound(ValueError):
    """The requested review or publication attempt does not exist."""


class ResolutionConflict(ValueError):
    """The publication cannot be resolved using this attestation."""


async def attest_not_published(
    factory: async_sessionmaker[AsyncSession],
    *,
    review_id: UUID,
    attempt_id: UUID,
    payload_sha256: str,
    head_sha: str,
) -> None:
    """Record a user's assertion after automatic reconciliation has stopped.

    This is an operator assertion, not proof that GitHub rejected a request.
    It never starts a new publication or contacts GitHub.
    """
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        attempt = await session.get(PublicationAttempt, attempt_id)
        if review is None or attempt is None or attempt.review_id != review_id:
            raise ResolutionNotFound("publication attempt not found")
        if (
            review.deletion_requested
            or review.head_sha != head_sha
            or attempt.payload_hash != payload_sha256
        ):
            raise ResolutionConflict("publication identity changed")
        if (attempt.status, attempt.error, review.publication_status) == (
            "failed",
            "operator_attested_not_published",
            "failed",
        ):
            return
        if attempt.status != "unknown" or review.publication_status != "unknown":
            raise ResolutionConflict("publication is not unknown")
        job = await session.scalar(
            select(Job)
            .where(
                Job.review_id == review_id,
                Job.kind == "reconcile",
                Job.action_key == f"reconcile:{attempt.id}",
            )
            .with_for_update()
        )
        active = await session.scalar(
            select(Job.id).where(Job.review_id == review_id, Job.status == "running").limit(1)
        )
        if job is None or job.status != "completed" or active is not None:
            raise ResolutionConflict("automatic reconciliation is not finished")
        attempt.status = "failed"
        attempt.error = "operator_attested_not_published"
        review.publication_status = "failed"
        await append_event(
            session,
            review_id=review_id,
            event_type="publication_resolved",
            stage="failed",
            payload={
                "attempt_id": str(attempt_id),
                "resolution": "operator_attested_not_published",
            },
        )
