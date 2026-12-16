"""Review-scoped, budgeted read-only tool dispatch for model proposals."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db.events import append_event
from app.db.models import Review, ReviewFile
from app.integrations.model_provider import ToolRequest
from app.services.budget_dispatch import BudgetedDispatch
from app.services.cancellation import CancellationRequested
from app.services.changed_files import ChangedFile
from app.services.context_discovery import discover_directory, search_cached_text
from app.services.github import GitHubReadClient
from app.services.job_leases import JobLease, JobLeaseService
from app.services.snapshots import PullRequestSnapshot
from app.services.source_blobs import SourceSide, source_target
from app.services.source_cache import SourceReader


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Transient tool result; repository text must not be logged or checkpointed."""

    call_id: str
    name: str
    data: dict[str, Any] = field(repr=False)


class ReadOnlyTools:
    """Constructed for a single review/lease; never exposes publication or a shell."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient,
        leases: JobLeaseService,
        lease: JobLease,
        dispatch: BudgetedDispatch,
    ) -> None:
        self._settings, self._leases, self._lease, self._dispatch = (
            settings,
            leases,
            lease,
            dispatch,
        )
        self._github = GitHubReadClient(
            http_client, token=settings.github_token, before_attempt=dispatch.before_github_attempt
        )

    async def execute(self, request: ToolRequest) -> ToolResult:
        """Execute one typed proposal; charge dispatch and each underlying GitHub attempt."""
        result = await self._dispatch.tool(lambda: self._execute(request), timeout_seconds=60)
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is None or review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            await append_event(
                session,
                review_id=review.id,
                event_type=f"tool_{request.name}",
                stage="running",
                payload={},
            )
        return result

    async def _execute(self, request: ToolRequest) -> ToolResult:
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is None or review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if review.snapshot_data is None:
                raise ValueError("captured snapshot is unavailable")
            snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
            if (review.base_sha, review.merge_base_sha, review.head_sha) != (
                snapshot.base_sha,
                snapshot.merge_base_sha,
                snapshot.head_sha,
            ):
                raise ValueError("captured snapshot does not match review")
            rows = list(
                await session.scalars(
                    select(ReviewFile).where(ReviewFile.review_id == self._lease.review_id)
                )
            )
            files: dict[str, ChangedFile] = {}
            allowed: dict[tuple[str, str], ChangedFile] = {}
            for row in rows:
                if row.file_data is None or row.side not in {"LEFT", "RIGHT"}:
                    raise ValueError("invalid captured file metadata")
                file = ChangedFile.model_validate(row.file_data)
                side: SourceSide = "LEFT" if row.side == "LEFT" else "RIGHT"
                _, revision, path, present = source_target(snapshot, file, side)
                if not present or (row.path, row.revision) != (path, revision):
                    raise ValueError("captured file does not match snapshot")
                if file.filename in files and files[file.filename] != file:
                    raise ValueError("inconsistent file metadata")
                files[file.filename] = file
                allowed[(side, path)] = file
            if len(files) != snapshot.changed_files:
                raise ValueError("captured file listing is incomplete")

        directory = request.path or ""
        if request.name == "read_file":
            selected = allowed.get((request.side, directory))
            expected_sha: str | None = None
            if selected is None:
                # Re-discover the parent at the captured commit. A model cannot
                # supply an object SHA or authorize its own arbitrary path.
                parent = str(PurePosixPath(directory).parent)
                listing = await discover_directory(
                    self._github,
                    snapshot,
                    request.side,
                    "" if parent == "." else parent,
                    self._leases,
                    self._lease,
                )
                found = next(
                    (
                        item
                        for item in listing.paths
                        if item.path == directory and item.kind == "file"
                    ),
                    None,
                )
                if listing.status != "available" or found is None:
                    raise ValueError("file is outside the discovered snapshot scope")
                expected_sha = found.object_sha
                # Synthetic metadata is used only to select the pinned side;
                # it is never persisted as a changed file or a diff location.
                selected = ChangedFile(
                    filename=directory,
                    status="removed" if request.side == "LEFT" else "added",
                    sha=found.object_sha,
                    additions=0,
                    deletions=0,
                )
                files[selected.filename] = selected
            assert request.start_line is not None and request.end_line is not None
            reader = SourceReader(
                self._github,
                snapshot,
                tuple(files.values()),
                self._leases,
                self._lease,
                max_file_bytes=self._settings.max_file_bytes,
                max_context_bytes=self._settings.max_context_bytes,
                max_context_files=self._settings.max_context_files,
            )
            result = await reader.read(
                selected, request.side, start_line=request.start_line, end_line=request.end_line
            )
            evidence = result.evidence
            if (
                evidence is not None
                and expected_sha is not None
                and evidence.blob_sha != expected_sha
            ):
                raise ValueError("cached file differs from discovered snapshot")
            data: dict[str, Any] = {
                "status": result.status,
                "path": result.path,
                "repository_id": result.repository.id,
                "revision": result.revision,
                "side": request.side,
                "failure_kind": result.failure_kind,
            }
            if evidence is not None:
                data.update(
                    {
                        "content_sha256": evidence.content_sha256,
                        "blob_sha": evidence.blob_sha,
                        "lines": [
                            {"number": line.number, "text": line.text} for line in evidence.lines
                        ],
                    }
                )
        elif request.name in {"list_tree", "find_related_paths"}:
            result_tree = await discover_directory(
                self._github, snapshot, request.side, directory, self._leases, self._lease
            )
            paths = result_tree.paths
            if request.name == "find_related_paths":
                assert request.query is not None
                paths = tuple(
                    item for item in paths if request.query.casefold() in item.path.casefold()
                )
            data = {
                "status": result_tree.status,
                "failure_kind": result_tree.failure_kind,
                "repository_id": result_tree.repository.id,
                "revision": result_tree.revision,
                "side": request.side,
                "scope": "directory",
                "directory": result_tree.directory,
                "truncated": result_tree.truncated,
                "paths": [{"path": item.path, "kind": item.kind} for item in paths],
            }
        elif request.name == "search_cached_code":
            assert request.query is not None
            search = await search_cached_text(
                snapshot,
                request.side,
                directory,
                request.query,
                self._leases,
                self._lease,
                max_files=min(self._settings.max_context_files, 100),
                max_bytes=min(self._settings.max_context_bytes, 1_000_000),
            )
            data = {
                "status": "available",
                "repository_id": search.repository.id,
                "revision": search.revision,
                "side": request.side,
                "scope": search.scope,
                "directory": search.directory,
                "truncated": search.truncated,
                "searched_paths": list(search.searched_paths),
                "matches": [
                    {"path": match.path, "line": match.line, "text": match.text}
                    for match in search.matches
                ],
            }
        else:
            raise ValueError("unsupported read-only tool")
        return ToolResult(request.call_id, request.name, data)
