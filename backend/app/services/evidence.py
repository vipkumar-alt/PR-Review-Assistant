"""Read recorded, review-scoped evidence without exposing entire cached blobs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import RetrievedRange, Review, SourceCache
from app.services.snapshots import PullRequestSnapshot
from app.services.source_blobs import contains_private_key, is_likely_secret


class EvidenceNotFound(LookupError):
    """No evidence with this identity belongs to the requested review."""


class EvidenceUnavailable(ValueError):
    """Previously recorded evidence no longer passes integrity checks."""


@dataclass(frozen=True, slots=True)
class Evidence:
    id: UUID
    repository_id: str
    revision: str
    path: str
    content_sha256: str
    start_line: int
    end_line: int
    lines: tuple[str, ...] = field(repr=False)


async def read_evidence(
    factory: async_sessionmaker[AsyncSession], review_id: UUID, evidence_id: UUID
) -> Evidence:
    """Return only a recorded bounded range after snapshot and cache verification."""
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None or review.deletion_requested:
            raise EvidenceNotFound
        evidence = await session.scalar(
            select(RetrievedRange).where(
                RetrievedRange.id == evidence_id, RetrievedRange.review_id == review_id
            )
        )
        if evidence is None:
            raise EvidenceNotFound
        try:
            snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
            if (review.base_sha, review.merge_base_sha, review.head_sha) != (
                snapshot.base_sha,
                snapshot.merge_base_sha,
                snapshot.head_sha,
            ):
                raise ValueError
            identities = {
                (str(snapshot.base_repository.id), snapshot.merge_base_sha),
                (str(snapshot.head_repository.id), snapshot.head_sha),
            }
            if (evidence.source_repo, evidence.revision) not in identities:
                raise ValueError
        except ValueError:
            raise EvidenceUnavailable from None
        source = await session.scalar(
            select(SourceCache).where(
                SourceCache.review_id == review_id,
                SourceCache.source_repo == evidence.source_repo,
                SourceCache.sha == evidence.revision,
                SourceCache.path == evidence.path,
            )
        )
        if source is None or is_likely_secret(evidence.path):
            raise EvidenceUnavailable
        data = source.content.encode("utf-8")
        if (
            len(data) != source.byte_count
            or len(data) > 1_000_000
            or b"\x00" in data
            or contains_private_key(source.content)
            or hashlib.sha256(data).hexdigest() != source.content_hash
            or source.content_hash != evidence.content_hash
            or not 1 <= evidence.start_line <= evidence.end_line
            or evidence.end_line - evidence.start_line >= 200
        ):
            raise EvidenceUnavailable
        lines = source.content.split("\n") if source.content else []
        if lines and lines[-1] == "":
            lines.pop()
        if evidence.end_line > len(lines):
            raise EvidenceUnavailable
        return Evidence(
            evidence.id,
            evidence.source_repo,
            evidence.revision,
            evidence.path,
            evidence.content_hash,
            evidence.start_line,
            evidence.end_line,
            tuple(lines[evidence.start_line - 1 : evidence.end_line]),
        )
