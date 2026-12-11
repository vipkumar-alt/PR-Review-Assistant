"""Select and persist changed-file scope using captured snapshot metadata."""

from __future__ import annotations

from dataclasses import asdict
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
from app.services.python_scope import select_python_scope
from app.services.snapshots import PullRequestSnapshot
from app.services.source_blobs import SourceResult, SourceSide, source_target
from app.services.source_cache import SourceReader


async def select_review_scope(
    github: GitHubReadClient,
    leases: JobLeaseService,
    lease: JobLease,
    settings: Settings,
) -> tuple[UUID, ...]:
    """Persist metadata-only scope per captured side; completed rows replay safely."""
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        if review.snapshot_data is None:
            raise ValueError("review snapshot is missing")
        snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
        if (review.base_sha, review.merge_base_sha, review.head_sha) != (
            snapshot.base_sha,
            snapshot.merge_base_sha,
            snapshot.head_sha,
        ):
            raise ValueError("stored snapshot identity does not match review")
        rows = list(
            await session.scalars(
                select(ReviewFile)
                .where(ReviewFile.review_id == review.id)
                .order_by(ReviewFile.path, ReviewFile.side)
            )
        )
        collected: dict[str, ChangedFile] = {}
        actual_sides: set[tuple[str, str]] = set()
        pending: list[tuple[UUID, ChangedFile, SourceSide]] = []
        for row in rows:
            if row.file_data is None or row.side not in {"LEFT", "RIGHT"}:
                raise ValueError("captured file metadata is missing or invalid")
            file = ChangedFile.model_validate(row.file_data)
            side: SourceSide = "LEFT" if row.side == "LEFT" else "RIGHT"
            _, revision, path, present = source_target(snapshot, file, side)
            if not present or (row.path, row.revision) != (path, revision):
                raise ValueError("captured file does not match snapshot")
            if file.filename in collected and collected[file.filename] != file:
                raise ValueError("inconsistent captured file metadata")
            collected[file.filename] = file
            actual_sides.add((file.filename, side))
            if row.scope_data is None:
                pending.append((row.id, file, side))
        if len(collected) != snapshot.changed_files:
            raise ValueError("captured file listing is incomplete")
        files = tuple(collected.values())
        sides: tuple[SourceSide, ...] = ("LEFT", "RIGHT")
        expected_sides = {
            (file.filename, side)
            for file in files
            for side in sides
            if source_target(snapshot, file, side)[3]
        }
        if actual_sides != expected_sides or len(actual_sides) != len(rows):
            raise ValueError("captured file sides are incomplete")

    reader = SourceReader(
        github,
        snapshot,
        files,
        leases,
        lease,
        max_file_bytes=settings.max_file_bytes,
        max_context_bytes=settings.max_context_bytes,
        max_context_files=settings.max_context_files,
    )
    for row_id, file, side in pending:
        repo, revision, path, _ = source_target(snapshot, file, side)
        placeholder = SourceResult("unavailable", repo, revision, path)
        initial = select_python_scope(
            file,
            snapshot,
            side,
            placeholder,
            max_source_bytes=min(settings.max_file_bytes, 1_000_000),
        )
        patch = map_patch(file, snapshot)
        if initial.reason in {"unsupported_language", "generated_or_vendor"}:
            scope = initial
        elif patch.status != "complete":
            # A missing patch cannot support source locations, even if text exists.
            scope = initial
            data = asdict(scope)
            data["reason"] = "patch_" + patch.status
        else:
            source = await reader.load_blob(file, side)
            scope = select_python_scope(
                file,
                snapshot,
                side,
                source,
                max_source_bytes=min(settings.max_file_bytes, 1_000_000),
            )
        if (
            initial.reason not in {"unsupported_language", "generated_or_vendor"}
            and patch.status != "complete"
        ):
            scope_data = data
        else:
            scope_data = asdict(scope)
        async with leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            target = await session.get(ReviewFile, row_id)
            if review is None or review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if (
                review.snapshot_data != snapshot.model_dump(mode="json")
                or target is None
                or target.review_id != lease.review_id
            ):
                raise ValueError("captured snapshot changed during scope selection")
            if target.scope_data is None:
                target.scope_data = scope_data
                target.skip_reason = scope_data["reason"]
            elif target.scope_data != scope_data:
                raise ValueError("scope changed concurrently")

    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        rows = list(
            await session.scalars(select(ReviewFile).where(ReviewFile.review_id == review.id))
        )
        if any(row.scope_data is None for row in rows):
            raise ValueError("scope selection is incomplete")
        eligible = tuple(
            sorted(
                (
                    row.id
                    for row in rows
                    if row.scope_data and row.scope_data.get("status") == "available"
                ),
                key=str,
            )
        )
        coverage = dict(review.coverage or {})
        if not coverage.get("scope_selected"):
            coverage["scope_selected"] = True
            review.coverage = coverage
            await append_event(
                session,
                review_id=review.id,
                event_type="scope_selected",
                stage="running",
                payload={
                    "eligible_sides": len(eligible),
                    "skipped_sides": len(rows) - len(eligible),
                },
            )
        return eligible
