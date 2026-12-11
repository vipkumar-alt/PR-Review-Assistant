"""Capture an immutable, public GitHub pull request comparison identity."""

from __future__ import annotations

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from app.services.github import GitHubReadClient, InvalidPullRequestUrl, PullRequestIdentity


class SnapshotError(ValueError):
    """GitHub metadata is incomplete, unsafe, private, or changed during capture."""


class _Owner(BaseModel):
    login: str


class _Repository(BaseModel):
    id: int = Field(gt=0, strict=True)
    name: str
    owner: _Owner
    private: StrictBool

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value: str) -> str:
        if not value:
            raise ValueError("missing repository name")
        return value


class _Revision(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    repo: _Repository


class _PullMetadata(BaseModel):
    number: int = Field(gt=0, strict=True)
    base: _Revision
    head: _Revision
    changed_files: int = Field(ge=0, strict=True)


class _Commit(BaseModel):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class _Comparison(BaseModel):
    base_commit: _Commit
    merge_base_commit: _Commit


class RepositorySnapshot(BaseModel):
    """A captured public repository identity, including its immutable GitHub ID."""

    model_config = ConfigDict(frozen=True)
    id: int = Field(gt=0, strict=True)
    owner: str
    name: str

    @model_validator(mode="after")
    def validate_repository_identity(self) -> RepositorySnapshot:
        PullRequestIdentity(self.owner, self.name, 1)
        return self


class PullRequestSnapshot(BaseModel):
    """Captured comparison identity; source selection is explicit for each side."""

    model_config = ConfigDict(frozen=True)
    pull_number: int = Field(gt=0, le=2**63 - 1, strict=True)
    base_repository: RepositorySnapshot
    head_repository: RepositorySnapshot
    base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    merge_base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    changed_files: int = Field(ge=0, strict=True)


def verify_snapshot_metadata(
    raw: dict[str, object], identity: PullRequestIdentity, snapshot: PullRequestSnapshot
) -> None:
    """Reject a metadata response that no longer matches the captured snapshot."""
    metadata = _parse_metadata(raw, identity)
    expected_base = RepositorySnapshot(
        id=metadata.base.repo.id, owner=metadata.base.repo.owner.login, name=metadata.base.repo.name
    )
    expected_head = RepositorySnapshot(
        id=metadata.head.repo.id, owner=metadata.head.repo.owner.login, name=metadata.head.repo.name
    )
    if (
        metadata.number != snapshot.pull_number
        or expected_base != snapshot.base_repository
        or expected_head != snapshot.head_repository
        or metadata.base.sha != snapshot.base_sha
        or metadata.head.sha != snapshot.head_sha
        or metadata.changed_files != snapshot.changed_files
    ):
        raise SnapshotError("pull request no longer matches the captured snapshot")


def _parse_metadata(raw: dict[str, object], identity: PullRequestIdentity) -> _PullMetadata:
    try:
        metadata = _PullMetadata.model_validate(raw)
        if metadata.number != identity.number:
            raise SnapshotError("GitHub returned an unexpected pull request")
        for repo in (metadata.base.repo, metadata.head.repo):
            PullRequestIdentity(repo.owner.login, repo.name, identity.number)
            if repo.private:
                raise SnapshotError("private repositories are outside the supported scope")
        if (metadata.base.repo.owner.login.casefold(), metadata.base.repo.name.casefold()) != (
            identity.owner.casefold(),
            identity.repo.casefold(),
        ):
            raise SnapshotError("GitHub returned an unexpected base repository")
        base_name = (metadata.base.repo.owner.login.casefold(), metadata.base.repo.name.casefold())
        head_name = (metadata.head.repo.owner.login.casefold(), metadata.head.repo.name.casefold())
        if (metadata.base.repo.id == metadata.head.repo.id) != (base_name == head_name):
            raise SnapshotError("GitHub returned inconsistent repository identities")
        return metadata
    except (ValidationError, InvalidPullRequestUrl):
        raise SnapshotError("GitHub returned incomplete or invalid snapshot metadata") from None


async def capture_snapshot(
    github: GitHubReadClient, identity: PullRequestIdentity
) -> PullRequestSnapshot:
    """Capture and recheck metadata around a commit-pinned comparison request."""

    before = _parse_metadata(await github.get_pull_request(identity), identity)
    is_fork = before.head.repo.id != before.base.repo.id
    comparison_raw = await github.compare_commits(
        identity,
        before.base.sha,
        before.head.sha,
        fork_owner=before.head.repo.owner.login if is_fork else None,
    )
    try:
        comparison = _Comparison.model_validate(comparison_raw)
    except ValidationError:
        raise SnapshotError("GitHub returned incomplete comparison metadata") from None
    if comparison.base_commit.sha != before.base.sha:
        raise SnapshotError("GitHub comparison does not match the captured base revision")
    after = _parse_metadata(await github.get_pull_request(identity), identity)
    if before != after:
        raise SnapshotError("pull request changed during snapshot capture")
    return PullRequestSnapshot(
        pull_number=before.number,
        base_repository=RepositorySnapshot(
            id=before.base.repo.id, owner=before.base.repo.owner.login, name=before.base.repo.name
        ),
        head_repository=RepositorySnapshot(
            id=before.head.repo.id, owner=before.head.repo.owner.login, name=before.head.repo.name
        ),
        base_sha=before.base.sha,
        merge_base_sha=comparison.merge_base_commit.sha,
        head_sha=before.head.sha,
        changed_files=before.changed_files,
    )
