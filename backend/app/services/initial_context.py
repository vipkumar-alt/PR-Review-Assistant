"""Build bounded references to captured changed lines without checkpointing source."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select

from app.config import Settings
from app.db.events import append_event
from app.db.models import Review, ReviewFile
from app.services.cancellation import CancellationRequested
from app.services.changed_files import ChangedFile
from app.services.diff import map_patch
from app.services.github import GitHubReadClient
from app.services.job_leases import JobLease, JobLeaseService
from app.services.snapshots import PullRequestSnapshot
from app.services.source_blobs import SourceSide, source_target
from app.services.source_cache import SourceReader

_MAX_RANGES = 50
_MAX_LINES = 2000


def _ranges(value: Any) -> list[tuple[int, int]]:
    if not isinstance(value, list) or any(type(line) is not int or line < 1 for line in value):
        raise ValueError("invalid changed-line scope")
    ordered = sorted(set(value))
    if len(ordered) != len(value):
        raise ValueError("duplicate changed-line scope")
    ranges: list[tuple[int, int]] = []
    for line in ordered:
        if ranges and line == ranges[-1][1] + 1 and line - ranges[-1][0] < 200:
            ranges[-1] = (ranges[-1][0], line)
        else:
            ranges.append((line, line))
    return ranges


async def build_initial_context(
    github: GitHubReadClient,
    leases: JobLeaseService,
    lease: JobLease,
    settings: Settings,
) -> int:
    """Store range references and coverage only; caller reserves the context round."""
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
        coverage = dict(review.coverage or {})
        if "initial_context" in coverage:
            existing = coverage["initial_context"]
            if not isinstance(existing, dict) or not isinstance(existing.get("ranges"), list):
                raise ValueError("invalid stored context")
            return len(existing["ranges"])
        rows = list(
            await session.scalars(
                select(ReviewFile)
                .where(ReviewFile.review_id == review.id)
                .order_by(ReviewFile.path, ReviewFile.side)
            )
        )
        if any(row.scope_data is None or row.file_data is None for row in rows):
            raise ValueError("scope selection is incomplete")
        captured: dict[str, ChangedFile] = {}
        eligible: list[tuple[UUID, ChangedFile, SourceSide, list[tuple[int, int]]]] = []
        skipped = 0
        for row in rows:
            assert row.file_data is not None and row.scope_data is not None
            file = ChangedFile.model_validate(row.file_data)
            if row.side not in {"LEFT", "RIGHT"}:
                raise ValueError("invalid captured side")
            side: SourceSide = "LEFT" if row.side == "LEFT" else "RIGHT"
            _, revision, path, present = source_target(snapshot, file, side)
            if not present or (row.path, row.revision) != (path, revision):
                raise ValueError("captured file identity changed")
            if file.filename in captured and captured[file.filename] != file:
                raise ValueError("inconsistent captured file metadata")
            captured[file.filename] = file
            if row.scope_data.get("status") == "available":
                ranges = _ranges(row.scope_data.get("changed_lines"))
                patch = map_patch(file, snapshot)
                actual = {location.line for location in patch.locations if location.side == side}
                if patch.status != "complete" or set(row.scope_data["changed_lines"]) != actual:
                    raise ValueError("scope does not match captured patch")
                eligible.append((row.id, file, side, ranges))
            else:
                skipped += 1
        if len(captured) != snapshot.changed_files:
            raise ValueError("captured file listing is incomplete")

    reader = SourceReader(
        github,
        snapshot,
        tuple(captured.values()),
        leases,
        lease,
        max_file_bytes=settings.max_file_bytes,
        max_context_bytes=settings.max_context_bytes,
        max_context_files=settings.max_context_files,
    )
    refs: list[dict[str, Any]] = []
    line_count = 0
    partial = False
    for row_id, file, side, ranges in eligible:
        for start, end in ranges:
            if len(refs) >= _MAX_RANGES or line_count + end - start + 1 > _MAX_LINES:
                partial = True
                break
            result = await reader.read(file, side, start_line=start, end_line=end)
            if result.evidence is None:
                partial = True
                continue
            evidence = result.evidence
            refs.append(
                {
                    "file_id": str(row_id),
                    "repository_id": evidence.repository.id,
                    "revision": evidence.revision,
                    "path": evidence.path,
                    "side": side,
                    "start_line": start,
                    "end_line": end,
                    "content_sha256": evidence.content_sha256,
                    "blob_sha": evidence.blob_sha,
                }
            )
            line_count += end - start + 1
        if partial and (len(refs) >= _MAX_RANGES or line_count >= _MAX_LINES):
            break
    result_data = {
        "ranges": refs,
        "partial": partial or skipped > 0,
        "skipped_sides": skipped,
        "range_limit": _MAX_RANGES,
        "line_limit": _MAX_LINES,
    }
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        if review.snapshot_data != snapshot.model_dump(mode="json"):
            raise ValueError("captured snapshot changed")
        coverage = dict(review.coverage or {})
        existing = coverage.get("initial_context")
        if existing is not None:
            if existing != result_data:
                raise ValueError("initial context changed concurrently")
        else:
            coverage["initial_context"] = result_data
            review.coverage = coverage
            await append_event(
                session,
                review_id=review.id,
                event_type="context_prepared",
                stage="running",
                payload={"ranges": len(refs), "partial": result_data["partial"]},
            )
    return len(refs)
