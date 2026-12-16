"""Transactional claims and fencing for durable review jobs.

Graph execution is not wired yet. A future worker must check its lease before each
side effect and stop when renewal fails; a lease cannot interrupt an in-flight call.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.db.models import Job, Review


@dataclass(frozen=True)
class JobLease:
    """An individual claim; attempt is a monotonically increasing fencing token."""

    job_id: UUID
    review_id: UUID
    kind: str
    owner: str
    attempt: int


class LeaseLostError(RuntimeError):
    """A worker no longer owns an unexpired job lease."""


class JobLeaseService:
    """Claim and renew jobs with review-level serialization."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    @asynccontextmanager
    async def fenced_transaction(self, lease: JobLease) -> AsyncIterator[AsyncSession]:
        """Hold the job row lock and roll back mutations if ownership expires.

        Only bounded application database work belongs here. External calls and
        checkpoint writes use independent transactions and cannot be fenced here.
        """
        async with self._sessions.begin() as session:
            review_id = await session.scalar(
                select(Review.id)
                .where(Review.id == lease.review_id, Review.deletion_requested.is_(False))
                .with_for_update()
            )
            if review_id is None:
                raise LeaseLostError("review no longer exists")
            job = await session.scalar(select(Job).where(Job.id == lease.job_id).with_for_update())
            if job is None:
                raise LeaseLostError("job lease no longer exists")
            await self._verify_locked_lease(session, lease)
            yield session
            await session.flush()
            await self._verify_locked_lease(session, lease)

    @staticmethod
    async def _verify_locked_lease(session: AsyncSession, lease: JobLease) -> None:
        valid = await session.scalar(
            select(
                exists().where(
                    Job.id == lease.job_id,
                    Job.review_id == lease.review_id,
                    Job.status == "running",
                    Job.lease_owner == lease.owner,
                    Job.attempts == lease.attempt,
                    Job.lease_expires_at > func.clock_timestamp(),
                )
            )
        )
        if not valid:
            raise LeaseLostError("job lease has expired or changed owner")

    async def claim(
        self, owner: str, lease_seconds: int, *, kinds: frozenset[str] | None = None
    ) -> JobLease | None:
        if not owner.strip() or lease_seconds <= 0:
            raise ValueError("owner and a positive lease duration are required")
        active = aliased(Job)
        eligible = or_(
            and_(Job.status == "queued", Job.not_before <= func.clock_timestamp()),
            and_(Job.status == "running", Job.lease_expires_at <= func.clock_timestamp()),
        )
        if kinds is not None:
            if not kinds:
                return None
            eligible = and_(eligible, Job.kind.in_(kinds))
        active_for_review = exists().where(
            active.review_id == Review.id,
            active.status == "running",
            active.lease_expires_at > func.clock_timestamp(),
        )
        async with self._sessions.begin() as session:
            review = await session.scalar(
                select(Review)
                .where(
                    Review.deletion_requested.is_(False),
                    ~active_for_review,
                    exists().where(Job.review_id == Review.id, eligible),
                )
                .order_by(Review.created_at, Review.id)
                .limit(1)
                .with_for_update(skip_locked=True, of=Review)
            )
            if review is None:
                return None
            # A competing claim can commit between the candidate query's snapshot
            # and acquisition of this row lock. Recheck in a fresh statement.
            still_active = await session.scalar(
                select(
                    exists().where(
                        Job.review_id == review.id,
                        Job.status == "running",
                        Job.lease_expires_at > func.clock_timestamp(),
                    )
                )
            )
            if still_active:
                return None
            job = await session.scalar(
                select(Job)
                .where(Job.review_id == review.id, eligible)
                .order_by((Job.status == "running").desc(), Job.not_before, Job.id)
                .limit(1)
                .with_for_update()
            )
            if job is None:
                return None
            job.status = "running"
            job.lease_owner = owner
            job.attempts += 1
            job.heartbeat_at = func.clock_timestamp()
            job.lease_expires_at = func.clock_timestamp() + timedelta(seconds=lease_seconds)
            await session.flush()
            return JobLease(job.id, job.review_id, job.kind, owner, job.attempts)

    async def heartbeat(self, lease: JobLease, lease_seconds: int) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease duration must be positive")
        async with self._sessions.begin() as session:
            # Lock in the same order as fenced transactions and extend an
            # active budget clock atomically with this lease renewal.
            review = await session.scalar(
                select(Review).where(Review.id == lease.review_id).with_for_update()
            )
            if review is None:
                raise LeaseLostError("review no longer exists")
            statement = (
                update(Job)
                .where(
                    Job.id == lease.job_id,
                    Job.review_id == lease.review_id,
                    Job.status == "running",
                    Job.lease_owner == lease.owner,
                    Job.attempts == lease.attempt,
                    Job.lease_expires_at > func.clock_timestamp(),
                )
                .values(
                    heartbeat_at=func.clock_timestamp(),
                    lease_expires_at=func.clock_timestamp() + timedelta(seconds=lease_seconds),
                )
                .returning(Job.lease_expires_at)
            )
            expiry = await session.scalar(statement)
            if expiry is None:
                raise LeaseLostError("job lease has expired or changed owner")
            if review.usage and review.usage.get("active_clock") is not None:
                from app.services.budget_clock import clock_owned

                clock = review.usage["active_clock"]
                if clock_owned(clock, lease):
                    record = dict(review.usage)
                    record["active_clock"] = {**clock, "expires": expiry.isoformat()}
                    review.usage = record

    async def complete(self, lease: JobLease) -> None:
        """Complete a job only while its exact lease remains valid."""

        from app.services.cancellation import CancellationRequested

        async with self._sessions.begin() as session:
            review = await session.scalar(
                select(Review).where(Review.id == lease.review_id).with_for_update()
            )
            if review is None:
                raise LeaseLostError("review no longer exists")
            if review.cancellation_requested and lease.kind != "reconcile":
                raise CancellationRequested("review cancellation requested")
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
                .values(status="completed", lease_owner=None, lease_expires_at=None)
                .returning(Job.id)
            )
            if job_id is None:
                raise LeaseLostError("job lease has expired or changed owner")
            if lease.kind == "reconcile" and review.publication_status == "unknown":
                from app.db.events import append_event

                await append_event(
                    session,
                    review_id=review.id,
                    event_type="publication_reconciliation_finished",
                    stage="unknown",
                    payload={},
                )

    async def defer_reconciliation(self, lease: JobLease, delay_seconds: int) -> None:
        """Requeue a read-only reconciliation under the current fencing token."""
        if lease.kind != "reconcile" or delay_seconds <= 0:
            raise ValueError("invalid reconciliation retry")
        async with self._sessions.begin() as session:
            review = await session.scalar(
                select(Review).where(Review.id == lease.review_id).with_for_update()
            )
            if review is None or review.deletion_requested:
                raise LeaseLostError("review no longer exists")
            job_id = await session.scalar(
                update(Job)
                .where(
                    Job.id == lease.job_id,
                    Job.review_id == lease.review_id,
                    Job.kind == "reconcile",
                    Job.status == "running",
                    Job.lease_owner == lease.owner,
                    Job.attempts == lease.attempt,
                    Job.lease_expires_at > func.clock_timestamp(),
                )
                .values(
                    status="queued",
                    lease_owner=None,
                    lease_expires_at=None,
                    not_before=func.clock_timestamp() + timedelta(seconds=delay_seconds),
                )
                .returning(Job.id)
            )
            if job_id is None:
                raise LeaseLostError("job lease has expired or changed owner")
