"""Fake GitHub fixtures for public snapshot and fork identity capture."""

from __future__ import annotations

from copy import deepcopy

import httpx
import pytest
from pydantic import ValidationError

from app.services.github import GitHubReadClient, PullRequestIdentity
from app.services.snapshots import RepositorySnapshot, SnapshotError, capture_snapshot

BASE = "a" * 40
HEAD = "b" * 40
MERGE = "c" * 40


def test_snapshot_repository_identity_rejects_traversal() -> None:
    with pytest.raises(ValidationError):
        RepositorySnapshot(id=1, owner="user", name="../unsafe")


def pull_fixture(*, fork: bool = True) -> dict:
    base_repo = {"id": 11, "name": "project", "owner": {"login": "upstream"}, "private": False}
    head_repo = {"id": 22, "name": "project", "owner": {"login": "contributor"}, "private": False}
    return {
        "number": 7,
        "changed_files": 3,
        "base": {"sha": BASE, "repo": base_repo},
        "head": {"sha": HEAD, "repo": head_repo if fork else base_repo},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("fork", [True, False])
async def test_capture_preserves_fork_repositories_and_pinned_revisions(fork: bool) -> None:
    urls: list[httpx.URL] = []

    async def fake(request: httpx.Request) -> httpx.Response:
        urls.append(request.url)
        if "/compare/" in request.url.path:
            return httpx.Response(
                200, json={"base_commit": {"sha": BASE}, "merge_base_commit": {"sha": MERGE}}
            )
        return httpx.Response(200, json=pull_fixture(fork=fork))

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        snapshot = await capture_snapshot(
            GitHubReadClient(client), PullRequestIdentity("upstream", "project", 7)
        )
    assert snapshot.base_repository.id == 11
    assert snapshot.head_repository.id == (22 if fork else 11)
    assert snapshot.head_repository.owner == ("contributor" if fork else "upstream")
    assert (snapshot.base_sha, snapshot.merge_base_sha, snapshot.head_sha) == (BASE, MERGE, HEAD)
    assert urls[1].path.endswith(f"/{BASE}...{'contributor:' if fork else ''}{HEAD}")
    assert urls[1].params["per_page"] == "1"
    assert len(urls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    [
        "private",
        "missing_fork",
        "wrong_base",
        "invalid_sha",
        "moved",
        "bad_comparison",
        "inconsistent_repo",
    ],
)
async def test_capture_rejects_unsafe_incomplete_or_moving_snapshot(problem: str) -> None:
    first = pull_fixture()
    second = deepcopy(first)
    comparison = {"base_commit": {"sha": BASE}, "merge_base_commit": {"sha": MERGE}}
    if problem == "private":
        first["head"]["repo"]["private"] = True
    elif problem == "missing_fork":
        first["head"]["repo"] = None
    elif problem == "wrong_base":
        first["base"]["repo"]["owner"]["login"] = "other"
    elif problem == "invalid_sha":
        first["head"]["sha"] = "../untrusted"
    elif problem == "moved":
        second["head"]["sha"] = "d" * 40
    elif problem == "inconsistent_repo":
        first["head"]["repo"]["id"] = first["base"]["repo"]["id"]
    else:
        comparison["base_commit"]["sha"] = "d" * 40
    count = 0

    async def fake(request: httpx.Request) -> httpx.Response:
        nonlocal count
        if "/compare/" in request.url.path:
            return httpx.Response(200, json=comparison)
        count += 1
        return httpx.Response(200, json=first if count == 1 else second)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        with pytest.raises(SnapshotError):
            await capture_snapshot(
                GitHubReadClient(client), PullRequestIdentity("upstream", "project", 7)
            )
