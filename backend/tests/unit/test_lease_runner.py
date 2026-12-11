"""Lease supervision must stop cooperative work on ownership failure."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.job_leases import JobLease, JobLeaseService, LeaseLostError
from app.services.lease_runner import run_with_lease


@pytest.mark.asyncio
async def test_failed_renewal_cancels_work() -> None:
    service = AsyncMock(spec=JobLeaseService)
    service.heartbeat.side_effect = [None, LeaseLostError("expired")]
    lease = JobLease(uuid4(), uuid4(), "start", "worker", 1)
    stopped = asyncio.Event()

    async def operation() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(LeaseLostError):
        await run_with_lease(service, lease, operation, lease_seconds=1, heartbeat_seconds=0.01)
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_failed_initial_check_does_not_start_work() -> None:
    service = AsyncMock(spec=JobLeaseService)
    service.heartbeat.side_effect = LeaseLostError("expired")
    operation = AsyncMock()
    lease = JobLease(uuid4(), uuid4(), "start", "worker", 1)

    with pytest.raises(LeaseLostError):
        await run_with_lease(service, lease, operation, lease_seconds=1, heartbeat_seconds=0.01)
    operation.assert_not_called()
