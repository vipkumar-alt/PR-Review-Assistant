"""Supervise a cooperative async operation while renewing its database lease."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.services.job_leases import JobLease, JobLeaseService, LeaseLostError

T = TypeVar("T")


async def run_with_lease(
    leases: JobLeaseService,
    lease: JobLease,
    operation: Callable[[], Awaitable[T]],
    *,
    lease_seconds: int,
    heartbeat_seconds: float,
) -> T:
    """Renew a claim during work and cancel cooperative work if renewal fails.

    An operation must propagate cancellation and fence each durable side effect.
    Cancellation cannot undo an external request already in flight.
    """
    if lease_seconds <= 0 or not 0 < heartbeat_seconds < lease_seconds / 2:
        raise ValueError("heartbeat interval must be positive and less than half the lease")

    async def renew() -> None:
        while True:
            await asyncio.sleep(heartbeat_seconds)
            try:
                await asyncio.wait_for(
                    leases.heartbeat(lease, lease_seconds), timeout=heartbeat_seconds
                )
            except LeaseLostError:
                raise
            except Exception as exc:
                raise LeaseLostError("lease renewal failed; work must stop") from exc

    # Check the claim before starting any handler, not just on the first timer tick.
    try:
        await asyncio.wait_for(leases.heartbeat(lease, lease_seconds), timeout=heartbeat_seconds)
    except LeaseLostError:
        raise
    except Exception as exc:
        raise LeaseLostError("lease verification failed; work was not started") from exc

    task = asyncio.ensure_future(operation())
    renewal = asyncio.create_task(renew())
    try:
        done, _ = await asyncio.wait({task, renewal}, return_when=asyncio.FIRST_COMPLETED)
        if renewal in done:
            await renewal
            raise LeaseLostError("lease renewal stopped unexpectedly")
        return await task
    finally:
        renewal.cancel()
        task.cancel()
        await asyncio.gather(renewal, task, return_exceptions=True)
