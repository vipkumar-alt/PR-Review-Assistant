"""Read Git blobs by a pinned snapshot without executing repository content."""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, StrictBool, ValidationError

from app.services.changed_files import ChangedFile
from app.services.github import (
    GitHubFailureKind,
    GitHubReadClient,
    GitHubReadError,
    PullRequestIdentity,
)
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot

SourceSide = Literal["LEFT", "RIGHT"]
SourceStatus = Literal[
    "available",
    "not_present",
    "unavailable",
    "unsafe",
    "binary",
    "oversized",
    "budget_exhausted",
    "incomplete_tree",
    "provider_error",
    "invalid_response",
]


class _CommitTree(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class _Commit(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    tree: _CommitTree


class _TreeEntry(BaseModel):
    path: str
    mode: str
    type: str
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    size: int | None = Field(default=None, ge=0, strict=True)


class _Tree(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    truncated: StrictBool
    tree: list[_TreeEntry]


class _Blob(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    size: int = Field(ge=0, strict=True)
    encoding: Literal["base64"]
    content: str


@dataclass(frozen=True, slots=True)
class SourceBlob:
    """Validated source text bound to a repository, commit, path, and blob."""

    repository: RepositorySnapshot
    revision: str
    path: str
    blob_sha: str
    byte_count: int
    content_sha256: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SourceResult:
    """Explicit source outcome; failures never contain fabricated content."""

    status: SourceStatus
    repository: RepositorySnapshot
    revision: str
    path: str
    blob: SourceBlob | None = None
    failure_kind: GitHubFailureKind | None = None


def source_target(
    snapshot: PullRequestSnapshot, file: ChangedFile, side: SourceSide
) -> tuple[RepositorySnapshot, str, str, bool]:
    """Resolve the exact snapshot and path for a changed-file side."""
    if side == "LEFT":
        path = file.previous_filename if file.status in {"renamed", "copied"} else file.filename
        if path is None:
            return snapshot.base_repository, snapshot.merge_base_sha, file.filename, False
        return snapshot.base_repository, snapshot.merge_base_sha, path, file.status != "added"
    if side == "RIGHT":
        return snapshot.head_repository, snapshot.head_sha, file.filename, file.status != "removed"
    raise ValueError("invalid diff side")


def is_likely_secret(path: str) -> bool:
    for part in path.casefold().split("/"):
        if (
            part == ".env"
            or part.startswith(".env.")
            or part in {"id_rsa", "id_ed25519", "credentials.json"}
            or part.endswith((".pem", ".key", ".p12", ".pfx"))
        ):
            return True
    return False


def contains_private_key(text: str) -> bool:
    return any(
        marker in text
        for marker in (
            "-----BEGIN PRIVATE KEY-----",
            "-----BEGIN RSA PRIVATE KEY-----",
            "-----BEGIN EC PRIVATE KEY-----",
            "-----BEGIN OPENSSH PRIVATE KEY-----",
        )
    )


async def load_source_blob(
    github: GitHubReadClient,
    snapshot: PullRequestSnapshot,
    file: ChangedFile,
    side: SourceSide,
    *,
    max_file_bytes: int,
    remaining_context_bytes: int,
    check_continue: Callable[[], Awaitable[None]] | None = None,
) -> SourceResult:
    """Walk nonrecursive Git trees to avoid dereferencing symlinks/submodules.

    Only the path implied by the captured changed file and side is accepted.
    The caller manages aggregate budgets and durable caching.
    """
    if max_file_bytes < 1 or remaining_context_bytes < 0:
        raise ValueError("invalid source byte budget")
    repo, revision, path, present = source_target(snapshot, file, side)

    def outcome(
        status: SourceStatus,
        blob: SourceBlob | None = None,
        failure_kind: GitHubFailureKind | None = None,
    ) -> SourceResult:
        return SourceResult(status, repo, revision, path, blob, failure_kind)

    if not present:
        return outcome("not_present")
    if is_likely_secret(path) or len(path.split("/")) > 32:
        return outcome("unsafe")
    identity = PullRequestIdentity(repo.owner, repo.name, snapshot.pull_number)

    async def get_object(kind: str, sha: str) -> dict[str, object]:
        if check_continue is not None:
            await check_continue()
        return await github.get_git_object(identity, kind=kind, sha=sha)

    try:
        commit = _Commit.model_validate(await get_object("commits", revision))
        if commit.sha != revision:
            return outcome("invalid_response")
        tree_sha = commit.tree.sha
        parts = path.split("/")
        entry: _TreeEntry | None = None
        for index, component in enumerate(parts):
            tree = _Tree.model_validate(await get_object("trees", tree_sha))
            if tree.sha != tree_sha:
                return outcome("invalid_response")
            if tree.truncated:
                return outcome("incomplete_tree")
            matches = [item for item in tree.tree if item.path == component]
            if len(matches) != 1:
                return outcome("unavailable" if not matches else "invalid_response")
            entry = matches[0]
            if index < len(parts) - 1:
                if entry.type != "tree" or entry.mode != "040000":
                    return outcome("unsafe")
                tree_sha = entry.sha
        if entry is None or entry.type != "blob" or entry.mode not in {"100644", "100755"}:
            return outcome("unsafe")
        if side == "RIGHT" and entry.sha != file.sha:
            return outcome("invalid_response")
        if entry.size is None:
            return outcome("invalid_response")
        if entry.size > max_file_bytes:
            return outcome("oversized")
        if entry.size > remaining_context_bytes:
            return outcome("budget_exhausted")
        blob = _Blob.model_validate(await get_object("blobs", entry.sha))
        if blob.sha != entry.sha or blob.size != entry.size:
            return outcome("invalid_response")
        encoded = blob.content.replace("\n", "").replace("\r", "")
        if len(encoded) > 4 * ((entry.size + 2) // 3):
            return outcome("invalid_response")
        data = base64.b64decode(encoded, validate=True)
        if (
            len(data) != entry.size
            or hashlib.sha1(
                f"blob {len(data)}\0".encode() + data, usedforsecurity=False
            ).hexdigest()
            != entry.sha
        ):
            return outcome("invalid_response")
        if b"\x00" in data:
            return outcome("binary")
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            return outcome("binary")
        if contains_private_key(decoded):
            return outcome("unsafe")
        return outcome(
            "available",
            SourceBlob(
                repository=repo,
                revision=revision,
                path=path,
                blob_sha=entry.sha,
                byte_count=len(data),
                content_sha256=hashlib.sha256(data).hexdigest(),
                text=decoded,
            ),
        )
    except GitHubReadError as exc:
        return outcome(
            "unavailable" if exc.status_code == 404 else "provider_error", failure_kind=exc.kind
        )
    except (ValidationError, ValueError, UnicodeEncodeError, binascii.Error):
        return outcome("invalid_response")
