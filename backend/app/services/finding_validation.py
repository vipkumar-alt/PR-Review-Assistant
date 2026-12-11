"""Deterministic grounding checks for model-generated review candidates."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import RetrievedRange, Review, ReviewFile, SourceCache
from app.graph.contracts import CandidateFinding, ReviewOutput, SourceLocation
from app.services.cancellation import CancellationRequested
from app.services.changed_files import ChangedFile
from app.services.diff import map_patch
from app.services.job_leases import JobLease, JobLeaseService
from app.services.python_scope import select_python_scope
from app.services.snapshots import PullRequestSnapshot
from app.services.source_blobs import SourceBlob, SourceResult, contains_private_key, source_target


@dataclass(frozen=True, slots=True)
class ValidatedCandidate:
    stable_id: str
    finding: CandidateFinding


@dataclass(frozen=True, slots=True)
class RejectedCandidate:
    index: int
    reason: Literal["location", "evidence", "duplicate"]


@dataclass(frozen=True, slots=True)
class ValidationReport:
    accepted: tuple[ValidatedCandidate, ...]
    rejected: tuple[RejectedCandidate, ...]


def _fingerprint(finding: CandidateFinding) -> str:
    loc = finding.location
    material = [
        finding.category,
        loc.repository_id,
        loc.revision,
        loc.path,
        loc.side,
        loc.start_line,
        loc.end_line,
        " ".join(finding.title.casefold().split()),
    ]
    return hashlib.sha256(
        json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


async def validate_candidates(
    output: ReviewOutput,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    after_validation: Callable[[AsyncSession, ValidationReport], Awaitable[None]] | None = None,
) -> ValidationReport:
    """Reject ungrounded candidates; do not persist or publish the result.

    A retrieved range proves the source was returned by the reader, not that a
    model's explanation is semantically correct. Human review remains required.
    """
    output = ReviewOutput.model_validate_json(output.model_dump_json())
    accepted: list[ValidatedCandidate] = []
    rejected: list[RejectedCandidate] = []
    seen: set[str] = set()
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        if review.snapshot_data is None:
            raise ValueError("captured snapshot is missing")
        snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
        if (review.base_sha, review.merge_base_sha, review.head_sha) != (
            snapshot.base_sha,
            snapshot.merge_base_sha,
            snapshot.head_sha,
        ):
            raise ValueError("captured snapshot identity changed")

        async def source(location: SourceLocation, expected_hash: str | None) -> SourceCache | None:
            repo = snapshot.base_repository if location.side == "LEFT" else snapshot.head_repository
            revision = snapshot.merge_base_sha if location.side == "LEFT" else snapshot.head_sha
            if location.repository_id != repo.id or location.revision != revision:
                return None
            cache = await session.scalar(
                select(SourceCache).where(
                    SourceCache.review_id == lease.review_id,
                    SourceCache.source_repo == str(repo.id),
                    SourceCache.sha == revision,
                    SourceCache.path == location.path,
                )
            )
            if cache is None:
                return None
            data = cache.content.encode("utf-8")
            if (
                len(data) != cache.byte_count
                or hashlib.sha256(data).hexdigest() != cache.content_hash
                or (expected_hash is not None and expected_hash != cache.content_hash)
                or b"\x00" in data
                or contains_private_key(cache.content)
            ):
                return None
            lines = cache.content.split("\n") if cache.content else []
            if lines and lines[-1] == "":
                lines.pop()
            if location.end_line > len(lines) or location.end_line - location.start_line >= 200:
                return None
            returned = await session.scalar(
                select(RetrievedRange.id)
                .where(
                    RetrievedRange.review_id == lease.review_id,
                    RetrievedRange.source_repo == str(repo.id),
                    RetrievedRange.revision == revision,
                    RetrievedRange.path == location.path,
                    RetrievedRange.content_hash == cache.content_hash,
                    RetrievedRange.start_line <= location.start_line,
                    RetrievedRange.end_line >= location.end_line,
                )
                .limit(1)
            )
            return cache if returned is not None else None

        for index, finding in enumerate(output.findings):
            location = finding.location
            row = await session.scalar(
                select(ReviewFile).where(
                    ReviewFile.review_id == lease.review_id,
                    ReviewFile.side == location.side,
                    ReviewFile.path == location.path,
                    ReviewFile.revision == location.revision,
                )
            )
            cache = await source(location, None)
            valid = row is not None and row.file_data is not None and cache is not None
            if valid:
                assert row is not None and row.file_data is not None and cache is not None
                file = ChangedFile.model_validate(row.file_data)
                repo, revision, path, present = source_target(snapshot, file, location.side)
                patch = map_patch(file, snapshot)
                data = cache.content.encode("utf-8")
                blob_sha = hashlib.sha1(
                    f"blob {len(data)}\0".encode() + data, usedforsecurity=False
                ).hexdigest()
                blob = SourceBlob(
                    repo, revision, path, blob_sha, len(data), cache.content_hash, cache.content
                )
                try:
                    scope = select_python_scope(
                        file,
                        snapshot,
                        location.side,
                        SourceResult("available", repo, revision, path, blob),
                        max_source_bytes=max(1, min(len(data), 1_000_000)),
                    )
                    valid = (
                        present
                        and scope.status == "available"
                        and patch.supports_range(
                            location.path, location.side, location.start_line, location.end_line
                        )
                    )
                except ValueError:
                    valid = False
            if not valid:
                rejected.append(RejectedCandidate(index, "location"))
                continue
            if any(
                [
                    await source(item.source, item.content_sha256) is None
                    for item in finding.evidence
                ]
            ):
                rejected.append(RejectedCandidate(index, "evidence"))
                continue
            stable_id = _fingerprint(finding)
            if stable_id in seen:
                rejected.append(RejectedCandidate(index, "duplicate"))
                continue
            seen.add(stable_id)
            accepted.append(ValidatedCandidate(stable_id, finding))
        report = ValidationReport(tuple(accepted), tuple(rejected))
        if after_validation is not None:
            await after_validation(session, report)
        return report
