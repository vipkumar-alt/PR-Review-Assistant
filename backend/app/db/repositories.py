"""Application database operations; transaction boundaries belong to services."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, Review


class ReviewRepository:
    """Persist review records within the caller's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, review_id: UUID, pr_url: str, model: str) -> Review:
        review = Review(id=review_id, pr_url=pr_url, model=model, status="queued")
        self.session.add(review)
        await self.session.flush()
        return review

    async def get(self, review_id: UUID) -> Review | None:
        return await self.session.get(Review, review_id)


class JobRepository:
    """Persist durable jobs within the caller's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_start(self, review_id: UUID) -> Job:
        job = Job(review_id=review_id, kind="start", status="queued", action_key="start")
        self.session.add(job)
        await self.session.flush()
        return job
