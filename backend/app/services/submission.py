"""Transactional persistence of a review and its initial durable job."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.repositories import JobRepository, ReviewRepository


async def submit_review(
    session_factory: async_sessionmaker[AsyncSession], *, pr_url: str, model: str
) -> UUID:
    """Atomically enqueue a review; callers must validate the PR URL before calling.

    URL parsing and the HTTP submission endpoint are implemented in later phases.
    A new session and transaction ensure neither row can commit independently.
    """

    review_id = uuid4()
    async with session_factory.begin() as session:
        await ReviewRepository(session).create(review_id, pr_url, model)
        await JobRepository(session).create_start(review_id)
        await append_event(
            session, review_id=review_id, event_type="queued", stage="queued", payload={}
        )
    return review_id
