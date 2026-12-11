"""Pre-dispatch lease and cancellation guard for future external calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.services.cancellation import check_cancellation
from app.services.job_leases import JobLease, JobLeaseService

T = TypeVar("T")


async def guarded_external_call(
    leases: JobLeaseService,
    lease: JobLease,
    operation: Callable[[], Awaitable[T]],
    *,
    timeout_seconds: float,
) -> T:
    """Check lease/cancellation immediately before a bounded external call.

    This is not an atomic external fence: ownership can change after the check,
    and cancellation cannot retract an in-flight request. GitHub writes still
    require the separate durable publication-intent and reconciliation protocol.
    """
    if timeout_seconds <= 0:
        raise ValueError("timeout must be positive")
    await check_cancellation(leases, lease)
    async with asyncio.timeout(timeout_seconds):
        return await operation()
