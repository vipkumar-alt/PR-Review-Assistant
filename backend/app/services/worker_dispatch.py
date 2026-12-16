"""Single-job execution boundary for future review graph handlers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.db.session import create_session_factory
from app.services.cancellation import (
    CancellationRequested,
    check_cancellation,
    finalize_cancellation,
)
from app.services.job_failure import TerminalJobFailure, finalize_failure
from app.services.job_leases import JobLease, JobLeaseService
from app.services.lease_runner import run_with_lease

JobHandler = Callable[[JobLease], Awaitable[None]]


class RetryReconciliation(Exception):
    """Request a delayed, lease-fenced retry of a read-only reconciliation."""

    def __init__(self, delay_seconds: int) -> None:
        self.delay_seconds = delay_seconds
        super().__init__("reconciliation is unresolved")


class _LockAwareLeases(JobLeaseService):
    """Fail renewal if the connection holding the thread lock has failed."""

    def __init__(self, leases: JobLeaseService, connection: AsyncConnection) -> None:
        self._delegate = leases
        self._connection = connection

    async def heartbeat(self, lease: JobLease, lease_seconds: int) -> None:
        await self._connection.execute(text("SELECT 1"))
        await self._delegate.heartbeat(lease, lease_seconds)
        # A publication request already in flight cannot be retracted. Let its
        # bounded handler record a result or unknown state before finalizing the
        # cancellation. The handler checks cancellation before dispatch.
        if lease.kind not in {"reconcile", "publish"}:
            await check_cancellation(self._delegate, lease)


async def dispatch_one(
    engine: AsyncEngine,
    leases: JobLeaseService,
    handlers: Mapping[str, JobHandler],
    *,
    owner: str,
    lease_seconds: int,
    heartbeat_seconds: float,
) -> bool:
    """Claim supported work and hold a PostgreSQL session lock during its handler.

    A handler must cooperate with cancellation and fence its own database writes.
    The session lock prevents another compliant dispatcher from invoking the same
    thread while this connection remains alive, including after lease expiry.
    """

    if lease_seconds <= 0 or not 0 < heartbeat_seconds < lease_seconds / 2:
        raise ValueError("heartbeat interval must be positive and less than half the lease")
    lease = await leases.claim(owner, lease_seconds, kinds=frozenset(handlers))
    if lease is None:
        return False

    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        key = str(lease.review_id)
        locked = await connection.scalar(
            text("SELECT pg_try_advisory_lock(hashtextextended(:review_id, 0))"),
            {"review_id": key},
        )
        if not locked:
            # Leave the lease to expire; it is unsafe to run while another worker
            # still owns the thread lock.
            return False
        try:
            try:
                await run_with_lease(
                    _LockAwareLeases(leases, connection),
                    lease,
                    lambda: handlers[lease.kind](lease),
                    lease_seconds=lease_seconds,
                    heartbeat_seconds=heartbeat_seconds,
                )
                if lease.kind != "reconcile":
                    await check_cancellation(leases, lease)
                await leases.complete(lease)
            except RetryReconciliation as retry:
                await leases.defer_reconciliation(lease, retry.delay_seconds)
            except CancellationRequested:
                await finalize_cancellation(create_session_factory(engine), lease)
            except TerminalJobFailure as failure:
                try:
                    await finalize_failure(create_session_factory(engine), lease, failure)
                except CancellationRequested:
                    await finalize_cancellation(create_session_factory(engine), lease)
            return True
        finally:
            try:
                released = await connection.scalar(
                    text("SELECT pg_advisory_unlock(hashtextextended(:review_id, 0))"),
                    {"review_id": key},
                )
                if not released:
                    raise RuntimeError("thread lock was lost before release")
            except BaseException:
                # Never return a connection with a possibly held session lock to the pool.
                await connection.invalidate()
                raise
