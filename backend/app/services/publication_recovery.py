"""Recover abandoned possible publication dispatches without sending requests."""

from sqlalchemy import String, cast, exists, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Job, PublicationAttempt, Review


async def recover_abandoned_publication(factory: async_sessionmaker[AsyncSession]) -> bool:
    """Convert one expired sending job to unknown and enqueue a read-only check.

    The review row and the worker's advisory lock serialize recovery against
    live work. No assumption is made about whether an external request succeeded.
    """
    async with factory.begin() as session:
        expired_job = exists().where(
            Job.review_id == Review.id,
            Job.kind == "publish",
            Job.status == "running",
            Job.lease_expires_at <= func.clock_timestamp(),
            Job.action_key == literal("decision:") + cast(PublicationAttempt.decision_id, String),
        )
        review = await session.scalar(
            select(Review)
            .join(PublicationAttempt, PublicationAttempt.review_id == Review.id)
            .where(
                Review.deletion_requested.is_(False),
                Review.publication_status == "publishing",
                PublicationAttempt.status == "sending",
                expired_job,
                func.pg_try_advisory_xact_lock(func.hashtextextended(cast(Review.id, String), 0)),
            )
            .order_by(Review.created_at, Review.id)
            .limit(1)
            .with_for_update(skip_locked=True, of=Review)
        )
        if review is None:
            return False
        attempt = await session.scalar(
            select(PublicationAttempt)
            .where(
                PublicationAttempt.review_id == review.id, PublicationAttempt.status == "sending"
            )
            .with_for_update()
        )
        if attempt is None:
            return False
        job = await session.scalar(
            select(Job)
            .where(
                Job.review_id == review.id,
                Job.kind == "publish",
                Job.action_key == f"decision:{attempt.decision_id}",
                Job.status == "running",
                Job.lease_expires_at <= func.clock_timestamp(),
            )
            .with_for_update()
        )
        if job is None:
            return False
        job.status = "failed"
        job.error = "delivery_unknown"
        job.lease_owner = None
        job.lease_expires_at = None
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
        return True
