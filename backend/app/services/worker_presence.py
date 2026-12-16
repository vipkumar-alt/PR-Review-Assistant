"""Expiring, database-clock-based worker presence for local readiness."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import WorkerHeartbeat


async def heartbeat(engine: AsyncEngine, worker_id: UUID, ttl_seconds: int = 30) -> None:
    if ttl_seconds <= 0:
        raise ValueError("worker heartbeat TTL must be positive")
    expiry = func.clock_timestamp() + timedelta(seconds=ttl_seconds)
    statement = insert(WorkerHeartbeat).values(id=worker_id, expires_at=expiry)
    async with engine.begin() as connection:
        await connection.execute(
            statement.on_conflict_do_update(
                index_elements=[WorkerHeartbeat.id], set_={"expires_at": expiry}
            )
        )
        await connection.execute(
            delete(WorkerHeartbeat).where(
                WorkerHeartbeat.expires_at < func.clock_timestamp() - timedelta(days=1)
            )
        )


async def remove_heartbeat(engine: AsyncEngine, worker_id: UUID) -> None:
    async with engine.begin() as connection:
        await connection.execute(delete(WorkerHeartbeat).where(WorkerHeartbeat.id == worker_id))


async def worker_available(engine: AsyncEngine) -> bool:
    async with engine.connect() as connection:
        result = await connection.scalar(
            select(exists().where(WorkerHeartbeat.expires_at > func.clock_timestamp()))
        )
        return bool(result)
