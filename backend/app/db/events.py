"""Transactional event persistence and bounded ordered event replay."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Review, ReviewEvent


async def append_event(
    session: AsyncSession,
    *,
    review_id: UUID,
    event_type: str,
    stage: str | None,
    payload: dict[str, Any],
) -> ReviewEvent:
    """Add an event in the caller's transaction.

    The caller must provide an explicitly constructed, redacted payload; raw
    provider responses, repository content, and credentials are not allowed.
    """
    # Serialize allocations for one review until commit. PostgreSQL sequences
    # alone can produce IDs that commit out of order and would skip SSE events.
    review = await session.scalar(select(Review.id).where(Review.id == review_id).with_for_update())
    if review is None:
        raise ValueError("review not found")
    event = ReviewEvent(review_id=review_id, type=event_type, stage=stage, payload=payload)
    session.add(event)
    await session.flush()
    return event


async def list_events(
    session: AsyncSession, review_id: UUID, after_id: int, *, limit: int = 100
) -> list[ReviewEvent]:
    """Fetch a bounded batch strictly after the supplied event ID."""
    if after_id < 0 or not 1 <= limit <= 500:
        raise ValueError("invalid event cursor or batch size")
    result = await session.scalars(
        select(ReviewEvent)
        .where(ReviewEvent.review_id == review_id, ReviewEvent.id > after_id)
        .order_by(ReviewEvent.id)
        .limit(limit)
    )
    return list(result)


async def prune_events(session: AsyncSession, review_id: UUID, through_id: int) -> int:
    """Delete an explicit prefix and atomically advance that review's watermark.

    No automatic retention policy is enabled. Callers must authorize and commit
    this operation; the shared review lock serializes it with event append/replay.
    """
    if through_id < 0:
        raise ValueError("invalid retention cursor")
    review = await session.scalar(select(Review).where(Review.id == review_id).with_for_update())
    if review is None:
        raise ValueError("review not found")
    latest = await session.scalar(
        select(func.max(ReviewEvent.id)).where(
            ReviewEvent.review_id == review_id, ReviewEvent.id <= through_id
        )
    )
    if latest is not None:
        await session.execute(
            delete(ReviewEvent).where(ReviewEvent.review_id == review_id, ReviewEvent.id <= latest)
        )
        review.events_pruned_through = max(review.events_pruned_through, latest)
    return review.events_pruned_through
