"""Crash-resumable removal of local review records and checkpoint threads."""

from __future__ import annotations

from uuid import UUID

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.db.models import Job, Review


class DeletionConflictError(ValueError):
    """Deletion is unsafe while a review or publication is active."""


async def delete_local_review(
    engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
    *,
    review_id: UUID,
    checkpoint_url: str,
) -> bool:
    """Mark intent, delete checkpoint thread, then delete application records.

    The durable marker prevents new claims if checkpoint cleanup or the process
    fails. Repeating this operation resumes cleanup. GitHub is never contacted.
    """
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None:
            return False
        if review.publication_status in {"pending", "publishing", "unknown"}:
            raise DeletionConflictError("publication is unresolved")
        if review.status not in {
            "awaiting_approval",
            "completed",
            "failed",
            "cancelled",
            "unsupported",
            "stale",
        }:
            raise DeletionConflictError("review is not paused or terminal")
        running = await session.scalar(
            select(Job.id).where(Job.review_id == review_id, Job.status == "running").limit(1)
        )
        if running is not None:
            raise DeletionConflictError("review has a running job")
        review.deletion_requested = True
        await session.execute(
            update(Job)
            .where(Job.review_id == review_id, Job.status == "queued")
            .values(status="cancelled")
        )

    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        key = str(review_id)
        if not await connection.scalar(
            text("SELECT pg_try_advisory_lock(hashtextextended(:review_id, 0))"), {"review_id": key}
        ):
            raise DeletionConflictError("review thread is still active")
        try:
            async with AsyncPostgresSaver.from_conn_string(checkpoint_url) as saver:
                await saver.adelete_thread(str(review_id))
            async with factory.begin() as session:
                review = await session.scalar(
                    select(Review).where(Review.id == review_id).with_for_update()
                )
                if review is None:
                    return False
                if not review.deletion_requested:
                    raise DeletionConflictError("deletion marker changed")
                if review.publication_status in {"pending", "publishing", "unknown"}:
                    raise DeletionConflictError("publication is unresolved")
                await session.execute(delete(Review).where(Review.id == review_id))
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
                await connection.invalidate()
                raise
