"""Bounded, snapshot-pinned path discovery and cached text search."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, StrictBool, ValidationError
from sqlalchemy import select

from app.db.models import Review, SourceCache
from app.services.cancellation import CancellationRequested, check_cancellation
from app.services.github import (
    GitHubFailureKind,
    GitHubReadClient,
    GitHubReadError,
    PullRequestIdentity,
)
from app.services.job_leases import JobLease, JobLeaseService
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.source_blobs import SourceSide, contains_private_key, is_likely_secret


class _TreeRef(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class _Commit(_TreeRef):
    tree: _TreeRef


class _Entry(_TreeRef):
    path: str
    mode: str
    type: str


class _Tree(_TreeRef):
    truncated: StrictBool
    tree: list[_Entry]


def _validate_directory(path: str) -> None:
    if path and (
        path.startswith("/")
        or "\\" in path
        or "\x00" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or len(path.split("/")) > 32
    ):
        raise ValueError("invalid relative directory")


def _target(snapshot: PullRequestSnapshot, side: SourceSide) -> tuple[RepositorySnapshot, str]:
    if side == "LEFT":
        return snapshot.base_repository, snapshot.merge_base_sha
    if side == "RIGHT":
        return snapshot.head_repository, snapshot.head_sha
    raise ValueError("invalid diff side")


@dataclass(frozen=True, slots=True)
class DiscoveredPath:
    path: str
    kind: Literal["file", "directory"]
    object_sha: str


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    repository: RepositorySnapshot
    revision: str
    directory: str
    status: Literal[
        "available",
        "unavailable",
        "unsafe",
        "incomplete_tree",
        "provider_error",
        "invalid_response",
    ]
    paths: tuple[DiscoveredPath, ...]
    truncated: bool
    failure_kind: GitHubFailureKind | None = None


async def discover_directory(
    github: GitHubReadClient,
    snapshot: PullRequestSnapshot,
    side: SourceSide,
    directory: str,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    max_entries: int = 100,
    timeout_seconds: float = 30,
) -> DiscoveryResult:
    """List one directory only, resolving every component without following links."""
    _validate_directory(directory)
    if not 1 <= max_entries <= 1000 or timeout_seconds <= 0:
        raise ValueError("invalid discovery limit")
    repo, revision = _target(snapshot, side)
    identity = PullRequestIdentity(repo.owner, repo.name, snapshot.pull_number)

    def result(
        status: Literal[
            "available",
            "unavailable",
            "unsafe",
            "incomplete_tree",
            "provider_error",
            "invalid_response",
        ],
        paths: tuple[DiscoveredPath, ...] = (),
        truncated: bool = False,
        failure_kind: GitHubFailureKind | None = None,
    ) -> DiscoveryResult:
        return DiscoveryResult(repo, revision, directory, status, paths, truncated, failure_kind)

    async def fetch(kind: str, sha: str) -> dict[str, object]:
        await check_cancellation(leases, lease)
        return await github.get_git_object(identity, kind=kind, sha=sha)

    async def tree(sha: str) -> _Tree:
        value = _Tree.model_validate(await fetch("trees", sha))
        if value.sha != sha:
            raise ValueError("tree identity mismatch")
        return value

    try:
        async with asyncio.timeout(timeout_seconds):
            async with leases.fenced_transaction(lease) as session:
                review = await session.get(Review, lease.review_id)
                if review is not None and review.cancellation_requested:
                    raise CancellationRequested("review cancellation requested")
                if review is None or (review.base_sha, review.merge_base_sha, review.head_sha) != (
                    snapshot.base_sha,
                    snapshot.merge_base_sha,
                    snapshot.head_sha,
                ):
                    raise RuntimeError("review no longer matches captured snapshot")
            commit = _Commit.model_validate(await fetch("commits", revision))
            if commit.sha != revision:
                return result("invalid_response")
            tree_sha = commit.tree.sha
            for component in directory.split("/") if directory else ():
                parent = await tree(tree_sha)
                if parent.truncated:
                    return result("incomplete_tree", truncated=True)
                matches = [entry for entry in parent.tree if entry.path == component]
                if len(matches) != 1:
                    return result("unavailable" if not matches else "invalid_response")
                if matches[0].type != "tree" or matches[0].mode != "040000":
                    return result("unsafe")
                tree_sha = matches[0].sha
            listing = await tree(tree_sha)
            if listing.truncated:
                return result("incomplete_tree", truncated=True)
            paths: list[DiscoveredPath] = []
            seen: set[str] = set()
            omitted = False
            for entry in listing.tree:
                if (
                    not entry.path
                    or entry.path in {".", ".."}
                    or "/" in entry.path
                    or "\\" in entry.path
                    or "\x00" in entry.path
                    or entry.path in seen
                ):
                    return result("invalid_response")
                seen.add(entry.path)
                path = f"{directory}/{entry.path}" if directory else entry.path
                if is_likely_secret(path):
                    omitted = True
                    continue
                if entry.type == "tree" and entry.mode == "040000":
                    kind: Literal["file", "directory"] = "directory"
                elif entry.type == "blob" and entry.mode in {"100644", "100755"}:
                    kind = "file"
                else:
                    omitted = True
                    continue
                paths.append(DiscoveredPath(path, kind, entry.sha))
            paths.sort(key=lambda item: item.path)
            return result(
                "available", tuple(paths[:max_entries]), omitted or len(paths) > max_entries
            )
    except GitHubReadError as exc:
        return result(
            "unavailable" if exc.status_code == 404 else "provider_error", failure_kind=exc.kind
        )
    except TimeoutError:
        return result("provider_error", failure_kind="transient")
    except (ValidationError, ValueError):
        return result("invalid_response")


@dataclass(frozen=True, slots=True)
class SearchMatch:
    path: str
    line: int
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CacheSearchResult:
    repository: RepositorySnapshot
    revision: str
    directory: str
    searched_paths: tuple[str, ...]
    matches: tuple[SearchMatch, ...]
    truncated: bool
    scope: Literal["cached_text_only"] = "cached_text_only"


async def search_cached_text(
    snapshot: PullRequestSnapshot,
    side: SourceSide,
    directory: str,
    query: str,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    max_files: int = 20,
    max_bytes: int = 500_000,
    max_matches: int = 50,
) -> CacheSearchResult:
    """Search only already-cached text within one repository and pinned revision."""
    _validate_directory(directory)
    if not query or len(query) > 200 or "\n" in query or "\x00" in query:
        raise ValueError("invalid search query")
    if not 1 <= max_files <= 100 or not 1 <= max_bytes <= 1_000_000 or not 1 <= max_matches <= 100:
        raise ValueError("invalid search budget")
    repo, revision = _target(snapshot, side)
    paths: list[str] = []
    matches: list[SearchMatch] = []
    truncated = False
    used = 0
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is not None and review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        if review is None or (review.base_sha, review.merge_base_sha, review.head_sha) != (
            snapshot.base_sha,
            snapshot.merge_base_sha,
            snapshot.head_sha,
        ):
            raise ValueError("review no longer matches captured snapshot")
        statement = select(SourceCache).where(
            SourceCache.review_id == lease.review_id,
            SourceCache.source_repo == str(repo.id),
            SourceCache.sha == revision,
        )
        if directory:
            statement = statement.where(
                SourceCache.path.startswith(directory + "/", autoescape=True)
            )
        rows = list(
            await session.scalars(statement.order_by(SourceCache.path).limit(max_files + 1))
        )
        for item in rows:
            if len(paths) >= max_files or used + item.byte_count > max_bytes:
                truncated = True
                break
            data = item.content.encode("utf-8")
            if (
                is_likely_secret(item.path)
                or len(data) != item.byte_count
                or b"\x00" in data
                or hashlib.sha256(data).hexdigest() != item.content_hash
                or contains_private_key(item.content)
            ):
                raise ValueError("cached source failed integrity validation")
            used += len(data)
            paths.append(item.path)
            lines = item.content.split("\n") if item.content else []
            if lines and lines[-1] == "":
                lines.pop()
            for line_number, line in enumerate(lines, 1):
                if query in line:
                    if len(matches) == max_matches or len(line) > 500:
                        truncated = True
                        if len(matches) == max_matches:
                            break
                    matches.append(SearchMatch(item.path, line_number, line[:500]))
            if len(matches) == max_matches:
                truncated = True
                break
    return CacheSearchResult(repo, revision, directory, tuple(paths), tuple(matches), truncated)
