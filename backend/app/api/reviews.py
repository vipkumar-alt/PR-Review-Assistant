"""Read-only review snapshots for SSE recovery and future detail views."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import Finding, PublicationAttempt, Review

router = APIRouter(prefix="/api/reviews", tags=["reviews"])


class FindingSnapshot(BaseModel):
    stable_id: str
    severity: str
    category: str
    disposition: str
    original: dict[str, Any]
    current: dict[str, Any]
    location: dict[str, Any]
    evidence: list[Any]


class PublicationSnapshot(BaseModel):
    status: str
    github_review_id: str | None
    github_url: str | None


class ReviewSnapshot(BaseModel):
    id: UUID
    pr_url: str
    status: str
    draft_revision: int
    snapshot: dict[str, str | None]
    coverage: dict[str, Any] | None
    model: str | None
    usage: dict[str, Any] | None
    publication_status: str
    cancellation_requested: bool
    deletion_requested: bool
    findings: list[FindingSnapshot]
    publication_attempts: list[PublicationSnapshot]


@router.get("/{review_id}", response_model=ReviewSnapshot)
async def get_review(review_id: UUID, request: Request) -> ReviewSnapshot:
    """Return the persisted snapshot without starting or resuming work."""
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None:
            raise HTTPException(status_code=404, detail="review not found")
        findings = list(
            await session.scalars(
                select(Finding)
                .where(
                    Finding.review_id == review_id, Finding.draft_revision == review.draft_revision
                )
                .order_by(Finding.stable_id)
            )
        )
        attempts = list(
            await session.scalars(
                select(PublicationAttempt)
                .where(PublicationAttempt.review_id == review_id)
                .order_by(PublicationAttempt.id)
            )
        )
        return ReviewSnapshot(
            id=review.id,
            pr_url=review.pr_url,
            status=review.status,
            draft_revision=review.draft_revision,
            snapshot={
                "repo_identity": review.repo_identity,
                "base_sha": review.base_sha,
                "merge_base_sha": review.merge_base_sha,
                "head_sha": review.head_sha,
            },
            coverage=review.coverage,
            model=review.model,
            usage=review.usage,
            publication_status=review.publication_status,
            cancellation_requested=review.cancellation_requested,
            deletion_requested=review.deletion_requested,
            findings=[
                FindingSnapshot(
                    stable_id=f.stable_id,
                    severity=f.severity,
                    category=f.category,
                    disposition=f.disposition,
                    original=f.original,
                    current=f.current,
                    location=f.location,
                    evidence=f.evidence,
                )
                for f in findings
            ],
            publication_attempts=[
                PublicationSnapshot(
                    status=p.status, github_review_id=p.github_review_id, github_url=p.github_url
                )
                for p in attempts
            ],
        )
