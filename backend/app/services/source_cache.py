"""Lease-fenced durable source caching and bounded numbered evidence ranges."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.db.models import RetrievedRange, Review, SourceCache, SourceOutcome
from app.services.cancellation import CancellationRequested, check_cancellation
from app.services.changed_files import ChangedFile
from app.services.github import GitHubFailureKind, GitHubReadClient
from app.services.job_leases import JobLease, JobLeaseService
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.source_blobs import (
    SourceBlob,
    SourceResult,
    SourceSide,
    SourceStatus,
    contains_private_key,
    is_likely_secret,
    load_source_blob,
    source_target,
)


@dataclass(frozen=True, slots=True)
class NumberedLine:
    number: int
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SourceEvidence:
    """A bounded numbered source range tied to an immutable snapshot."""

    repository: RepositorySnapshot
    revision: str
    path: str
    blob_sha: str
    content_sha256: str
    start_line: int
    end_line: int
    lines: tuple[NumberedLine, ...]


# This status is separate from acquisition states because the source can be
# cached successfully while a particular requested range is invalid.
LiteralRangeStatus = Literal["invalid_range"]


@dataclass(frozen=True, slots=True)
class EvidenceResult:
    status: SourceStatus | LiteralRangeStatus
    repository: RepositorySnapshot
    revision: str
    path: str
    evidence: SourceEvidence | None = None
    failure_kind: GitHubFailureKind | None = None


class SourceReader:
    """Read only captured changed-file paths and persist unique bounded blobs.

    A snapshot and changed-file list must come from the trusted capture pipeline,
    not model-supplied input. The lease is verified before cache access and writes.
    """

    def __init__(
        self,
        github: GitHubReadClient,
        snapshot: PullRequestSnapshot,
        files: tuple[ChangedFile, ...],
        leases: JobLeaseService,
        lease: JobLease,
        *,
        max_file_bytes: int,
        max_context_bytes: int,
        max_context_files: int,
        timeout_seconds: float = 60,
    ) -> None:
        if min(max_file_bytes, max_context_bytes, max_context_files) < 1 or timeout_seconds <= 0:
            raise ValueError("source budgets and timeout must be positive")
        self._github, self._snapshot, self._files = github, snapshot, files
        self._leases, self._lease = leases, lease
        self._max_file, self._max_bytes, self._max_files = (
            max_file_bytes,
            max_context_bytes,
            max_context_files,
        )
        self._timeout = timeout_seconds

    async def read(
        self, file: ChangedFile, side: SourceSide, *, start_line: int, end_line: int
    ) -> EvidenceResult:
        """Return at most 200 exact numbered lines from a captured changed file."""
        if file not in self._files:
            raise ValueError("file is not part of the captured changed-file listing")
        repo, revision, path, _ = source_target(self._snapshot, file, side)
        if (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or isinstance(end_line, bool)
            or not isinstance(end_line, int)
            or start_line < 1
            or end_line < start_line
            or end_line - start_line + 1 > 200
        ):
            return EvidenceResult("invalid_range", repo, revision, path)
        loaded = await self.load_blob(file, side)
        if loaded.blob is None:
            return EvidenceResult(
                loaded.status, repo, revision, path, failure_kind=loaded.failure_kind
            )
        cached = loaded.blob
        lines = cached.text.split("\n") if cached.text else []
        if lines and lines[-1] == "":
            lines.pop()
        if end_line > len(lines):
            return EvidenceResult("invalid_range", repo, revision, path)
        evidence = SourceEvidence(
            repo,
            revision,
            path,
            cached.blob_sha,
            cached.content_sha256,
            start_line,
            end_line,
            tuple(
                NumberedLine(index, lines[index - 1]) for index in range(start_line, end_line + 1)
            ),
        )
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is None or review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if (review.base_sha, review.merge_base_sha, review.head_sha) != (
                self._snapshot.base_sha,
                self._snapshot.merge_base_sha,
                self._snapshot.head_sha,
            ):
                raise ValueError("review no longer matches captured snapshot")
            cache = await session.scalar(
                select(SourceCache).where(
                    SourceCache.review_id == self._lease.review_id,
                    SourceCache.source_repo == str(repo.id),
                    SourceCache.sha == revision,
                    SourceCache.path == path,
                )
            )
            if cache is None or cache.content_hash != cached.content_sha256:
                raise ValueError("cached source changed before evidence recording")
            await session.execute(
                insert(RetrievedRange)
                .values(
                    id=uuid4(),
                    review_id=self._lease.review_id,
                    source_repo=str(repo.id),
                    revision=revision,
                    path=path,
                    start_line=start_line,
                    end_line=end_line,
                    content_hash=cached.content_sha256,
                )
                .on_conflict_do_nothing(constraint="uq_retrieved_range")
            )
        return EvidenceResult("available", repo, revision, path, evidence)

    async def load_blob(self, file: ChangedFile, side: SourceSide) -> SourceResult:
        """Return one validated cached blob to trusted backend scope selection."""
        if file not in self._files:
            raise ValueError("file is not part of the captured changed-file listing")
        repo, revision, path, present = source_target(self._snapshot, file, side)

        async def outcome(
            status: SourceStatus, failure_kind: GitHubFailureKind | None = None
        ) -> SourceResult:
            await self._record_outcome(repo, revision, path, side, status, failure_kind)
            return SourceResult(status, repo, revision, path, failure_kind=failure_kind)

        if not present:
            return await outcome("not_present")
        if is_likely_secret(path) or len(path.split("/")) > 32:
            return await outcome("unsafe")
        cached, remaining, available = await self._read_cache(repo, revision, path)
        if cached is None:
            if not available:
                return await outcome("budget_exhausted")
            try:
                async with asyncio.timeout(self._timeout):
                    loaded = await load_source_blob(
                        self._github,
                        self._snapshot,
                        file,
                        side,
                        max_file_bytes=self._max_file,
                        remaining_context_bytes=remaining,
                        check_continue=lambda: check_cancellation(self._leases, self._lease),
                    )
            except TimeoutError:
                return await outcome("provider_error", "transient")
            if loaded.blob is None:
                return await outcome(loaded.status, loaded.failure_kind)
            cached = await self._save_cache(loaded)
            if cached is None:
                return await outcome("budget_exhausted")
        if side == "RIGHT" and cached.blob_sha != file.sha:
            raise ValueError("cached source does not match captured file blob")
        await self._record_outcome(repo, revision, path, side, "available")
        return SourceResult("available", repo, revision, path, cached)

    async def _record_outcome(
        self,
        repo: RepositorySnapshot,
        revision: str,
        path: str,
        side: SourceSide,
        status: SourceStatus,
        failure_kind: GitHubFailureKind | None = None,
    ) -> None:
        """Persist a retryable, review-scoped outcome under the active lease."""
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is not None and review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if review is None or (review.base_sha, review.merge_base_sha, review.head_sha) != (
                self._snapshot.base_sha,
                self._snapshot.merge_base_sha,
                self._snapshot.head_sha,
            ):
                raise ValueError("review no longer matches captured snapshot")
            item = await session.scalar(
                select(SourceOutcome).where(
                    SourceOutcome.review_id == self._lease.review_id,
                    SourceOutcome.source_repo == str(repo.id),
                    SourceOutcome.revision == revision,
                    SourceOutcome.path == path,
                    SourceOutcome.side == side,
                )
            )
            if item is None:
                session.add(
                    SourceOutcome(
                        review_id=self._lease.review_id,
                        source_repo=str(repo.id),
                        revision=revision,
                        path=path,
                        side=side,
                        status=status,
                        failure_kind=failure_kind,
                    )
                )
            else:
                item.status = status
                item.failure_kind = failure_kind

    async def _read_cache(
        self, repo: RepositorySnapshot, revision: str, path: str
    ) -> tuple[SourceBlob | None, int, bool]:
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is not None and review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if review is None or (review.base_sha, review.merge_base_sha, review.head_sha) != (
                self._snapshot.base_sha,
                self._snapshot.merge_base_sha,
                self._snapshot.head_sha,
            ):
                raise ValueError("review no longer matches captured snapshot")
            item = await session.scalar(
                select(SourceCache).where(
                    SourceCache.review_id == self._lease.review_id,
                    SourceCache.source_repo == str(repo.id),
                    SourceCache.sha == revision,
                    SourceCache.path == path,
                )
            )
            count, total = (
                await session.execute(
                    select(
                        func.count(SourceCache.id),
                        func.coalesce(func.sum(SourceCache.byte_count), 0),
                    ).where(SourceCache.review_id == self._lease.review_id)
                )
            ).one()
            remaining = max(0, self._max_bytes - total)
            if item is None:
                return None, remaining, count < self._max_files
            data = item.content.encode("utf-8")
            if (
                len(data) != item.byte_count
                or len(data) > self._max_file
                or total > self._max_bytes
                or count > self._max_files
                or hashlib.sha256(data).hexdigest() != item.content_hash
                or b"\x00" in data
                or contains_private_key(item.content)
            ):
                raise ValueError("cached source failed integrity or budget validation")
            blob_sha = hashlib.sha1(
                f"blob {len(data)}\0".encode() + data, usedforsecurity=False
            ).hexdigest()
            return (
                SourceBlob(
                    repo, revision, path, blob_sha, len(data), item.content_hash, item.content
                ),
                remaining,
                True,
            )

    async def _save_cache(self, result: SourceResult) -> SourceBlob | None:
        blob = result.blob
        assert blob is not None
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is not None and review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if review is None or (review.base_sha, review.merge_base_sha, review.head_sha) != (
                self._snapshot.base_sha,
                self._snapshot.merge_base_sha,
                self._snapshot.head_sha,
            ):
                raise ValueError("review no longer matches captured snapshot")
            existing = await session.scalar(
                select(SourceCache).where(
                    SourceCache.review_id == self._lease.review_id,
                    SourceCache.source_repo == str(blob.repository.id),
                    SourceCache.sha == blob.revision,
                    SourceCache.path == blob.path,
                )
            )
            count, total = (
                await session.execute(
                    select(
                        func.count(SourceCache.id),
                        func.coalesce(func.sum(SourceCache.byte_count), 0),
                    ).where(SourceCache.review_id == self._lease.review_id)
                )
            ).one()
            if existing is not None:
                if (
                    existing.content_hash != blob.content_sha256
                    or existing.byte_count != blob.byte_count
                    or hashlib.sha256(existing.content.encode("utf-8")).hexdigest()
                    != existing.content_hash
                ):
                    raise ValueError("cached source conflicts with captured snapshot")
                if count > self._max_files or total > self._max_bytes:
                    return None
                return blob
            if count >= self._max_files or total + blob.byte_count > self._max_bytes:
                return None
            session.add(
                SourceCache(
                    review_id=self._lease.review_id,
                    source_repo=str(blob.repository.id),
                    sha=blob.revision,
                    path=blob.path,
                    content=blob.text,
                    content_hash=blob.content_sha256,
                    byte_count=blob.byte_count,
                )
            )
            return blob
