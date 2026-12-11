"""Retrieve a complete bounded changed-file listing for a captured PR snapshot."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.services.github import GitHubReadClient, PullRequestIdentity
from app.services.snapshots import PullRequestSnapshot, verify_snapshot_metadata

_GITHUB_MAX_FILES = 3000
_PAGE_SIZE = 100


class ChangedFilesError(ValueError):
    """Changed-file acquisition is incomplete, inconsistent, unsafe, or over budget."""


def _validate_relative_path(value: str) -> str:
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or "\x00" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError("unsafe repository path")
    return value


class ChangedFile(BaseModel):
    """Validated file metadata; patch completeness is determined in G04."""

    model_config = ConfigDict(frozen=True)
    filename: str
    previous_filename: str | None = None
    status: Literal["added", "removed", "modified", "renamed", "copied", "changed", "unchanged"]
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    additions: int = Field(ge=0, strict=True)
    deletions: int = Field(ge=0, strict=True)
    patch: str | None = None

    @field_validator("filename", "previous_filename")
    @classmethod
    def validate_path(cls, value: str | None) -> str | None:
        return None if value is None else _validate_relative_path(value)

    @model_validator(mode="after")
    def validate_rename(self) -> ChangedFile:
        if self.status == "renamed" and self.previous_filename is None:
            raise ValueError("renamed file has no previous path")
        return self


async def fetch_changed_files(
    github: GitHubReadClient,
    snapshot: PullRequestSnapshot,
    *,
    max_changed_files: int,
    max_diff_lines: int,
) -> tuple[ChangedFile, ...]:
    """Fetch every listed file or fail explicitly without returning a subset."""

    if (
        isinstance(max_changed_files, bool)
        or not isinstance(max_changed_files, int)
        or isinstance(max_diff_lines, bool)
        or not isinstance(max_diff_lines, int)
        or max_changed_files < 1
        or max_diff_lines < 1
    ):
        raise ValueError("file and diff limits must be positive")
    if snapshot.changed_files > min(max_changed_files, _GITHUB_MAX_FILES):
        raise ChangedFilesError("pull request exceeds the changed-file limit")
    identity = PullRequestIdentity(
        snapshot.base_repository.owner, snapshot.base_repository.name, snapshot.pull_number
    )
    verify_snapshot_metadata(await github.get_pull_request(identity), identity, snapshot)
    collected: list[ChangedFile] = []
    paths: set[str] = set()
    diff_lines = 0
    page = 1
    while True:
        raw_files, has_next = await github.list_pull_request_files(
            identity, page=page, per_page=_PAGE_SIZE
        )
        if len(raw_files) > _PAGE_SIZE:
            raise ChangedFilesError("GitHub returned an oversized file page")
        if not raw_files and has_next:
            raise ChangedFilesError("GitHub returned an empty page with more pages")
        for raw_file in raw_files:
            try:
                file = ChangedFile.model_validate(raw_file)
            except ValidationError:
                raise ChangedFilesError("GitHub returned invalid changed-file metadata") from None
            if file.filename in paths:
                raise ChangedFilesError("GitHub returned duplicate changed-file paths")
            paths.add(file.filename)
            collected.append(file)
            diff_lines += file.additions + file.deletions
            if len(collected) > max_changed_files or len(collected) > snapshot.changed_files:
                raise ChangedFilesError("changed-file count exceeds captured snapshot or limit")
            if diff_lines > max_diff_lines:
                raise ChangedFilesError("pull request exceeds the diff-line limit")
        if not has_next:
            break
        if len(collected) >= snapshot.changed_files or page >= _GITHUB_MAX_FILES:
            raise ChangedFilesError("GitHub pagination exceeds captured file count")
        page += 1
    if len(collected) != snapshot.changed_files:
        raise ChangedFilesError("GitHub changed-file listing is incomplete")
    verify_snapshot_metadata(await github.get_pull_request(identity), identity, snapshot)
    return tuple(collected)
