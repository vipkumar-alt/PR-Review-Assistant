"""PostgreSQL checkpoint writes fenced by the owning application job lease."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row

from app.services.job_leases import JobLease, LeaseLostError


class FencedPostgresSaver(AsyncPostgresSaver):
    """Write checkpoints and verify the job lease on the same connection.

    Application and checkpoint tables must reside in the same PostgreSQL
    database. This fails closed if the review/job tables are unavailable.
    """

    def __init__(self, connection: AsyncConnection[DictRow], lease: JobLease) -> None:
        super().__init__(connection)
        self._fence_connection = connection
        self._lease = lease
        self._write_lock = asyncio.Lock()

    def _validate_thread(self, config: RunnableConfig) -> None:
        if str(config.get("configurable", {}).get("thread_id", "")) != str(self._lease.review_id):
            raise LeaseLostError("checkpoint thread does not match the leased review")

    async def _check_lease(self, *, lock: bool) -> None:
        conn = self._fence_connection
        if lock:
            await conn.execute(
                "SELECT id FROM reviews WHERE id = %s FOR UPDATE", (self._lease.review_id,)
            )
            await conn.execute(
                "SELECT id FROM jobs WHERE id = %s FOR UPDATE", (self._lease.job_id,)
            )
        cursor = await conn.execute(
            "SELECT 1 FROM jobs j JOIN reviews r ON r.id = j.review_id "
            "WHERE j.id = %s AND j.review_id = %s AND j.status = 'running' "
            "AND j.lease_owner = %s AND j.attempts = %s "
            "AND j.lease_expires_at > clock_timestamp() AND NOT r.cancellation_requested "
            "AND NOT r.deletion_requested",
            (self._lease.job_id, self._lease.review_id, self._lease.owner, self._lease.attempt),
        )
        if await cursor.fetchone() is None:
            raise LeaseLostError("checkpoint write rejected: lease lost or review cancelled")

    @asynccontextmanager
    async def _fenced_write(self) -> AsyncIterator[None]:
        async with self._write_lock, self._fence_connection.transaction():
            await self._check_lease(lock=True)
            yield
            await self._check_lease(lock=False)

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        self._validate_thread(config)
        async with self._fenced_write():
            return await super().aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self._validate_thread(config)
        async with self._fenced_write():
            await super().aput_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("thread deletion requires the dedicated deletion service")

    async def acopy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        raise NotImplementedError("checkpoint thread copying is not supported")

    async def adelete_for_runs(self, run_ids: Sequence[str]) -> None:
        raise NotImplementedError("checkpoint run deletion is not supported")

    async def aprune(self, thread_ids: Sequence[str], *, strategy: str = "keep_latest") -> None:
        raise NotImplementedError("checkpoint pruning is not supported")


@asynccontextmanager
async def fenced_checkpointer(url: str, lease: JobLease) -> AsyncIterator[FencedPostgresSaver]:
    """Open a dedicated, lease-bound checkpointer; setup is a separate command."""
    async with await AsyncConnection.connect(url, autocommit=True, row_factory=dict_row) as conn:
        yield FencedPostgresSaver(conn, lease)
