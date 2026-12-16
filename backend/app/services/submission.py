"""Transactional persistence of a review and its initial durable job."""

from __future__ import annotations

from uuid import UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Review
from app.db.repositories import JobRepository, ReviewRepository
from app.services.github import InvalidPullRequestUrl, parse_pull_request_url


class RetryNotFound(LookupError):
    """The original review is unavailable."""


class RetryConflict(ValueError):
    """The original review cannot safely be retried."""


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


async def retry_review(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    previous_id: UUID,
    idempotency_key: str,
    model: str,
) -> UUID:
    """Create one fresh review per retry key, leaving the original checkpoint intact."""
    if not idempotency_key.strip() or len(idempotency_key) > 255:
        raise RetryConflict("invalid retry key")
    retry_id = uuid5(previous_id, idempotency_key)
    async with session_factory.begin() as session:
        original = await session.scalar(
            select(Review).where(Review.id == previous_id).with_for_update()
        )
        if original is None or original.deletion_requested:
            raise RetryNotFound("review not found")
        existing = await session.get(Review, retry_id)
        if existing is not None:
            if existing.previous_review_id != previous_id or existing.pr_url != original.pr_url:
                raise RetryConflict("retry key conflicts with an existing review")
            return retry_id
        if original.status not in {"failed", "stale"} or original.publication_status in {
            "pending",
            "publishing",
            "unknown",
        }:
            raise RetryConflict("review is not eligible for retry")
        try:
            pr_url = parse_pull_request_url(original.pr_url).canonical_url
        except InvalidPullRequestUrl:
            raise RetryConflict("original pull request URL is invalid") from None
        review = await ReviewRepository(session).create(retry_id, pr_url, model)
        review.previous_review_id = previous_id
        await JobRepository(session).create_start(retry_id)
        await append_event(
            session,
            review_id=retry_id,
            event_type="queued",
            stage="queued",
            payload={"previous_review_id": str(previous_id)},
        )
    return retry_id
