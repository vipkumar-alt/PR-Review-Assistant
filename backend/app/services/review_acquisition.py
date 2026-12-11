"""Capture and durably store one immutable PR snapshot and file listing."""

from __future__ import annotations

from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select

from app.db.events import append_event
from app.db.models import Review, ReviewFile
from app.services.cancellation import CancellationRequested
from app.services.changed_files import ChangedFile, fetch_changed_files
from app.services.github import GitHubReadClient, parse_pull_request_url
from app.services.job_leases import JobLease, JobLeaseService
from app.services.snapshots import PullRequestSnapshot, capture_snapshot
from app.services.source_blobs import SourceSide, source_target


class AcquisitionConflict(ValueError):
    """A previously captured review cannot be overwritten by a different snapshot."""


async def acquire_review_inputs(
    github: GitHubReadClient,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    max_changed_files: int,
    max_diff_lines: int,
) -> tuple[PullRequestSnapshot, tuple[UUID, ...]]:
    """Read GitHub outside transactions, then fence one atomic immutable capture.

    The supplied GitHub client must reserve and check cancellation before each
    request. Raw repository source stays out of graph state and event payloads.
    """
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        identity = parse_pull_request_url(review.pr_url)

    snapshot = await capture_snapshot(github, identity)
    files = await fetch_changed_files(
        github, snapshot, max_changed_files=max_changed_files, max_diff_lines=max_diff_lines
    )
    return snapshot, await persist_review_inputs(leases, lease, snapshot, files)


async def persist_review_inputs(
    leases: JobLeaseService,
    lease: JobLease,
    snapshot: PullRequestSnapshot,
    files: tuple[ChangedFile, ...],
) -> tuple[UUID, ...]:
    """Commit snapshot and per-side metadata atomically; identical replay is safe."""
    if len(files) != snapshot.changed_files or len({item.filename for item in files}) != len(files):
        raise ValueError("file listing does not match captured snapshot")
    entries: list[tuple[UUID, ChangedFile, SourceSide, str, str]] = []
    for file in files:
        for side in ("LEFT", "RIGHT"):
            repo, revision, path, present = source_target(snapshot, file, side)
            if present:
                key = f"{lease.review_id}:{repo.id}:{revision}:{side}:{path}"
                entries.append((uuid5(NAMESPACE_URL, key), file, side, revision, path))
    snapshot_json = snapshot.model_dump(mode="json")
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        identity = parse_pull_request_url(review.pr_url)
        if (
            identity.number != snapshot.pull_number
            or identity.owner.casefold() != snapshot.base_repository.owner.casefold()
            or identity.repo.casefold() != snapshot.base_repository.name.casefold()
        ):
            raise AcquisitionConflict("snapshot does not match submitted pull request")
        rows = list(
            await session.scalars(select(ReviewFile).where(ReviewFile.review_id == lease.review_id))
        )
        if review.snapshot_data is not None:
            if review.snapshot_data != snapshot_json or len(rows) != len(entries):
                raise AcquisitionConflict("captured snapshot cannot be replaced")
            existing = {row.id: row for row in rows}
            for row_id, file, side, revision, path in entries:
                row = existing.get(row_id)
                if (
                    row is None
                    or row.file_data != file.model_dump(mode="json")
                    or row.side != side
                    or row.revision != revision
                    or row.path != path
                ):
                    raise AcquisitionConflict("captured file metadata cannot be replaced")
            return tuple(row_id for row_id, *_ in entries)
        if rows or any(
            value is not None for value in (review.base_sha, review.merge_base_sha, review.head_sha)
        ):
            raise AcquisitionConflict("incomplete existing snapshot must be reconciled")
        review.snapshot_data = snapshot_json
        review.repo_identity = f"{snapshot.base_repository.owner}/{snapshot.base_repository.name}"
        review.pr_number = snapshot.pull_number
        review.base_sha, review.merge_base_sha, review.head_sha = (
            snapshot.base_sha,
            snapshot.merge_base_sha,
            snapshot.head_sha,
        )
        for row_id, file, side, revision, path in entries:
            session.add(
                ReviewFile(
                    id=row_id,
                    review_id=review.id,
                    old_path=file.previous_filename,
                    path=path,
                    status=file.status,
                    revision=revision,
                    side=side,
                    language="python" if path.endswith(".py") else None,
                    patch=file.patch,
                    file_data=file.model_dump(mode="json"),
                )
            )
        await append_event(
            session,
            review_id=review.id,
            event_type="snapshot_captured",
            stage="running",
            payload={"changed_files": len(files)},
        )
        return tuple(row_id for row_id, *_ in entries)
