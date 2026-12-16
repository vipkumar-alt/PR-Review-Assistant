"""Pinned source retrieval tests using fake GitHub responses."""

import base64
import hashlib

import httpx
import pytest

from app.services.changed_files import ChangedFile
from app.services.github import GitHubReadClient
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.source_blobs import load_source_blob

HEAD, BASE, MERGE, TREE = "a" * 40, "b" * 40, "c" * 40, "d" * 40


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


def snapshot() -> PullRequestSnapshot:
    return PullRequestSnapshot(
        pull_number=1,
        base_repository=RepositorySnapshot(id=1, owner="base", name="repo"),
        head_repository=RepositorySnapshot(id=2, owner="fork", name="repo"),
        base_sha=BASE,
        merge_base_sha=MERGE,
        head_sha=HEAD,
        changed_files=1,
    )


def changed(data: bytes, path: str = "new.py", status: str = "modified") -> ChangedFile:
    return ChangedFile.model_validate(
        {
            "filename": path,
            "status": status,
            "sha": blob_sha(data),
            "previous_filename": "old.py" if status == "renamed" else None,
            "additions": 1,
            "deletions": 1,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["LEFT", "RIGHT"])
async def test_pins_fork_rename_and_content(side: str) -> None:
    data = b"first\nsecond\n"
    seen: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        kind, sha = request.url.path.split("/")[-2:]
        if kind == "commits":
            return httpx.Response(200, json={"sha": sha, "tree": {"sha": TREE}})
        if kind == "trees":
            return httpx.Response(
                200,
                json={
                    "sha": TREE,
                    "truncated": False,
                    "tree": [
                        {
                            "path": "old.py" if side == "LEFT" else "new.py",
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob_sha(data),
                            "size": len(data),
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "sha": sha,
                "size": len(data),
                "encoding": "base64",
                "content": base64.b64encode(data).decode(),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        result = await load_source_blob(
            GitHubReadClient(client),
            snapshot(),
            changed(data, status="renamed"),
            side,
            max_file_bytes=100,
            remaining_context_bytes=100,
        )
    assert result.status == "available" and result.blob is not None
    assert result.blob.text == data.decode()
    assert result.path == ("old.py" if side == "LEFT" else "new.py")
    assert result.revision == (MERGE if side == "LEFT" else HEAD)
    assert all(
        url.startswith(
            f"https://api.github.com/repos/{'base' if side == 'LEFT' else 'fork'}/repo/git/"
        )
        for url in seen
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("truncated", "incomplete_tree"),
        ("symlink", "unsafe"),
        ("submodule", "unsafe"),
        ("oversized", "oversized"),
        ("budget", "budget_exhausted"),
        ("binary", "binary"),
        ("invalid_blob", "invalid_response"),
        ("missing", "unavailable"),
        ("provider", "provider_error"),
        ("sha_mismatch", "invalid_response"),
    ],
)
async def test_unavailable_source_is_never_fabricated(case: str, expected: str) -> None:
    data = b"\x00" if case == "binary" else b"hello"
    kinds: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        kind, sha = request.url.path.split("/")[-2:]
        kinds.append(kind)
        if case in {"missing", "provider"}:
            return httpx.Response(404 if case == "missing" else 403)
        if kind == "commits":
            return httpx.Response(200, json={"sha": sha, "tree": {"sha": TREE}})
        if kind == "trees":
            return httpx.Response(
                200,
                json={
                    "sha": TREE,
                    "truncated": case == "truncated",
                    "tree": [
                        {
                            "path": "new.py",
                            "mode": "120000"
                            if case == "symlink"
                            else ("160000" if case == "submodule" else "100644"),
                            "type": "commit" if case == "submodule" else "blob",
                            "sha": "e" * 40 if case == "sha_mismatch" else blob_sha(data),
                            "size": len(data),
                        }
                    ],
                },
            )
        content = b"wrong" if case == "invalid_blob" else data
        return httpx.Response(
            200,
            json={
                "sha": sha,
                "size": len(data),
                "encoding": "base64",
                "content": base64.b64encode(content).decode(),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        result = await load_source_blob(
            GitHubReadClient(client),
            snapshot(),
            changed(data),
            "RIGHT",
            max_file_bytes=1 if case == "oversized" else 100,
            remaining_context_bytes=1 if case == "budget" else 100,
        )
    assert result.status == expected and result.blob is None
    if case in {"oversized", "budget", "symlink", "submodule", "truncated", "sha_mismatch"}:
        assert "blobs" not in kinds


@pytest.mark.asyncio
async def test_secret_path_and_absent_side_make_no_request() -> None:
    async def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("unexpected request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        github = GitHubReadClient(client)
        secret = await load_source_blob(
            github,
            snapshot(),
            changed(b"x", ".env"),
            "RIGHT",
            max_file_bytes=10,
            remaining_context_bytes=10,
        )
        absent = await load_source_blob(
            github,
            snapshot(),
            changed(b"x", status="added"),
            "LEFT",
            max_file_bytes=10,
            remaining_context_bytes=10,
        )
    assert secret.status == "unsafe" and absent.status == "not_present"
