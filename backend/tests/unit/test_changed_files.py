"""Fake GitHub pages verify complete bounded PR-wide file acquisition."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import httpx
import pytest

from app.services.changed_files import ChangedFilesError, fetch_changed_files
from app.services.github import GitHubReadClient
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot, SnapshotError

BASE, HEAD, MERGE = "a" * 40, "b" * 40, "c" * 40
REPO = {"id": 11, "name": "project", "owner": {"login": "upstream"}, "private": False}


def metadata(count: int = 2) -> dict[str, Any]:
    return {
        "number": 7,
        "changed_files": count,
        "base": {"sha": BASE, "repo": REPO},
        "head": {"sha": HEAD, "repo": REPO},
    }


def snapshot(count: int = 2) -> PullRequestSnapshot:
    repo = RepositorySnapshot(id=11, owner="upstream", name="project")
    return PullRequestSnapshot(
        pull_number=7,
        base_repository=repo,
        head_repository=repo,
        base_sha=BASE,
        merge_base_sha=MERGE,
        head_sha=HEAD,
        changed_files=count,
    )


def file(path: str, *, additions: int = 1, deletions: int = 0, **extra: Any) -> dict[str, Any]:
    return {
        "filename": path,
        "status": "modified",
        "sha": "d" * 40,
        "additions": additions,
        "deletions": deletions,
        **extra,
    }


@pytest.mark.asyncio
async def test_paginates_without_following_untrusted_link_and_preserves_missing_patch() -> None:
    seen: list[httpx.URL] = []

    async def fake(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if request.url.path.endswith("/files"):
            if request.url.params["page"] == "1":
                return httpx.Response(
                    200,
                    json=[file("src/a.py", patch="@@ -1 +1 @@")],
                    headers={"Link": '<https://evil.test/steal>; rel="next"'},
                )
            return httpx.Response(200, json=[file("src/b.py", deletions=1)])
        return httpx.Response(200, json=metadata())

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        files = await fetch_changed_files(
            GitHubReadClient(client), snapshot(), max_changed_files=2, max_diff_lines=3
        )
    assert [item.filename for item in files] == ["src/a.py", "src/b.py"]
    assert files[0].patch is not None and files[1].patch is None
    assert all(url.host == "api.github.com" for url in seen)
    assert [url.params["page"] for url in seen if url.path.endswith("/files")] == ["1", "2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    ["missing_page", "duplicate", "extra", "unsafe_path", "bad_rename", "line_limit", "moved"],
)
async def test_incomplete_unsafe_or_oversized_results_never_return_a_subset(problem: str) -> None:
    calls = 0
    first = file("src/a.py")
    second = file("src/b.py")
    if problem == "duplicate":
        second["filename"] = first["filename"]
    elif problem == "unsafe_path":
        second["filename"] = "../unsafe.py"
    elif problem == "bad_rename":
        second["status"] = "renamed"
    elif problem == "line_limit":
        second["additions"] = 10

    async def fake(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path.endswith("/files"):
            if problem == "missing_page":
                return httpx.Response(200, json=[first])
            if problem == "extra":
                return httpx.Response(200, json=[first, second, file("src/c.py")])
            return httpx.Response(200, json=[first, second])
        calls += 1
        response = deepcopy(metadata())
        if problem == "moved" and calls > 1:
            response["head"]["sha"] = "e" * 40
        return httpx.Response(200, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        with pytest.raises((ChangedFilesError, SnapshotError)):
            await fetch_changed_files(
                GitHubReadClient(client), snapshot(), max_changed_files=3, max_diff_lines=3
            )


@pytest.mark.asyncio
async def test_over_file_limit_fails_before_any_network_request() -> None:
    async def no_call(_: httpx.Request) -> httpx.Response:
        pytest.fail("over-limit snapshot must not trigger a request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_call)) as client:
        with pytest.raises(ChangedFilesError, match="changed-file limit"):
            await fetch_changed_files(
                GitHubReadClient(client),
                snapshot(count=31),
                max_changed_files=30,
                max_diff_lines=3000,
            )
