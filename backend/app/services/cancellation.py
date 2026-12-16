"""Cooperative cancellation state for local review jobs."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Job, Review
from app.services.job_leases import JobLease, JobLeaseService, LeaseLostError


class CancellationRequested(LeaseLostError):
    """The current review must not start another operation or publication."""


async def request_cancellation(factory: async_sessionmaker[AsyncSession], review_id: UUID) -> bool:
    """Persist a cancellation flag and cancel queued jobs atomically.

    A running worker must observe the flag between bounded calls. An already
    in-flight external write cannot be retracted and still needs reconciliation.
    Returns false for absent reviews; repeating a request is idempotent.
    """
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None:
            return False
        if review.deletion_requested:
            return True
        if review.cancellation_requested or review.status in {
            "completed",
            "failed",
            "cancelled",
            "unsupported",
            "stale",
        }:
            return True
        review.cancellation_requested = True
        await session.execute(
            update(Job)
            .where(Job.review_id == review_id, Job.status == "queued", Job.kind != "reconcile")
            .values(status="cancelled")
        )
        running = await session.scalar(
            select(Job.id).where(Job.review_id == review_id, Job.status == "running").limit(1)
        )
        if running is None:
            review.status = "cancelled"
        await append_event(
            session,
            review_id=review_id,
            event_type="cancellation_requested",
            stage=review.status,
            payload={},
        )
        return True


async def check_cancellation(leases: JobLeaseService, lease: JobLease) -> None:
    """Check cancellation and lease ownership before starting another action."""
    async with leases.fenced_transaction(lease) as session:
        cancelled = await session.scalar(
            select(Review.cancellation_requested).where(Review.id == lease.review_id)
        )
        if cancelled is None or cancelled:
            raise CancellationRequested("review cancellation requested")


async def finalize_cancellation(factory: async_sessionmaker[AsyncSession], lease: JobLease) -> None:
    """Mark the leased job and review cancelled only while the lease is valid."""
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == lease.review_id).with_for_update()
        )
        if review is None or not review.cancellation_requested:
            raise LeaseLostError("review cancellation is no longer pending")
        job_id = await session.scalar(
            update(Job)
            .where(
                Job.id == lease.job_id,
                Job.review_id == lease.review_id,
                Job.status == "running",
                Job.lease_owner == lease.owner,
                Job.attempts == lease.attempt,
                Job.lease_expires_at > func.clock_timestamp(),
            )
            .values(status="cancelled", lease_owner=None, lease_expires_at=None)
            .returning(Job.id)
        )
        if job_id is None:
            raise LeaseLostError("job lease has expired or changed owner")
        review.status = "cancelled"
        await append_event(
            session,
            review_id=review.id,
            event_type="status_changed",
            stage="cancelled",
            payload={"status": "cancelled"},
        )
