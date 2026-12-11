"""Scope fixtures parse source as data and never import reviewed modules."""

import hashlib

import pytest

from app.services.changed_files import ChangedFile
from app.services.context_discovery import DiscoveredPath, DiscoveryResult
from app.services.python_scope import select_python_scope
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.source_blobs import SourceBlob, SourceResult

BASE, MERGE, HEAD = "a" * 40, "b" * 40, "c" * 40
SNAPSHOT = PullRequestSnapshot(
    pull_number=1,
    base_repository=RepositorySnapshot(id=1, owner="base", name="repo"),
    head_repository=RepositorySnapshot(id=2, owner="fork", name="repo"),
    base_sha=BASE,
    merge_base_sha=MERGE,
    head_sha=HEAD,
    changed_files=1,
)
TEXT = (
    "from .helpers import verify\n\ndef helper():\n    return 1\n\n"
    "def changed():\n    return helper()\n"
)


def fixture(
    path: str = "pkg/module.py",
    text: str = TEXT,
    patch: str | None = "@@ -7 +7 @@\n-    return helper()\n+    return helper()",
) -> tuple[ChangedFile, SourceResult]:
    data = text.encode()
    sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    file = ChangedFile(
        filename=path, status="modified", sha=sha, additions=1, deletions=1, patch=patch
    )
    blob = SourceBlob(
        SNAPSHOT.head_repository, HEAD, path, sha, len(data), hashlib.sha256(data).hexdigest(), text
    )
    return file, SourceResult("available", SNAPSHOT.head_repository, HEAD, path, blob)


def test_changed_functions_helpers_and_only_discovered_related_files() -> None:
    file, source = fixture()
    discovered = DiscoveryResult(
        SNAPSHOT.head_repository,
        HEAD,
        "pkg",
        "available",
        (
            DiscoveredPath("pkg/helpers.py", "file", "d" * 40),
            DiscoveredPath("tests/test_module.py", "file", "e" * 40),
            DiscoveredPath("pkg/unrelated.py", "file", "f" * 40),
        ),
        True,
    )
    result = select_python_scope(file, SNAPSHOT, "RIGHT", source, (discovered,))
    assert result.status == "available" and result.changed_lines == (7,)
    assert [(item.name, item.start_line, item.end_line) for item in result.changed_functions] == [
        ("changed", 6, 7)
    ]
    assert [item.name for item in result.local_helpers] == ["helper"]
    assert [(item.path, item.reason) for item in result.related_paths] == [
        ("pkg/helpers.py", "import"),
        ("tests/test_module.py", "test"),
    ]
    assert result.related_scope_incomplete


@pytest.mark.parametrize(
    ("path", "text", "patch", "reason"),
    [
        ("README.md", TEXT, "@@ -7 +7 @@\n-old\n+new", "unsupported_language"),
        ("vendor/module.py", TEXT, "@@ -7 +7 @@\n-old\n+new", "generated_or_vendor"),
        (
            "pkg/module.py",
            "# automatically generated\n" + TEXT,
            "@@ -7 +7 @@\n-old\n+new",
            "generated_or_vendor",
        ),
        ("pkg/module.py", TEXT, None, "patch_missing"),
        ("pkg/module.py", TEXT, "@@ -99 +99 @@\n-old\n+new", "patch_source_mismatch"),
        ("pkg/module.py", "def broken(:\n", "@@ -1 +1 @@\n-old\n+def broken(:", "invalid_python"),
    ],
)
def test_explicit_skips(path: str, text: str, patch: str | None, reason: str) -> None:
    file, source = fixture(path, text, patch)
    result = select_python_scope(file, SNAPSHOT, "RIGHT", source)
    assert result.status == "skipped" and result.reason == reason


def test_unavailable_source_and_mismatched_discovery_are_not_treated_as_evidence() -> None:
    file, source = fixture()
    unavailable = SourceResult("binary", SNAPSHOT.head_repository, HEAD, file.filename)
    assert select_python_scope(file, SNAPSHOT, "RIGHT", unavailable).reason == "binary"
    wrong = DiscoveryResult(SNAPSHOT.base_repository, MERGE, "", "available", (), False)
    with pytest.raises(ValueError, match="discovery"):
        select_python_scope(file, SNAPSHOT, "RIGHT", source, (wrong,))


def test_mismatched_patch_does_not_select_a_function() -> None:
    file, source = fixture(patch="@@ -7 +7 @@\n-old\n+invented")
    assert select_python_scope(file, SNAPSHOT, "RIGHT", source).reason == "patch_source_mismatch"


def test_repository_top_level_code_is_not_executed() -> None:
    text = "raise RuntimeError('must never run')\n\ndef run():\n    return 1\n"
    file, source = fixture(text=text, patch="@@ -4 +4 @@\n-old\n+    return 1")
    result = select_python_scope(file, SNAPSHOT, "RIGHT", source)
    assert result.status == "available"
    assert [item.name for item in result.changed_functions] == ["run"]


def test_renamed_left_side_uses_old_fork_identity_and_deletions() -> None:
    data = TEXT.encode()
    sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    file = ChangedFile(
        filename="new.py",
        previous_filename="old.py",
        status="renamed",
        sha=sha,
        additions=1,
        deletions=1,
        patch="@@ -7 +7 @@\n-    return helper()\n+    return helper()",
    )
    blob = SourceBlob(
        SNAPSHOT.base_repository,
        MERGE,
        "old.py",
        sha,
        len(data),
        hashlib.sha256(data).hexdigest(),
        TEXT,
    )
    source = SourceResult("available", SNAPSHOT.base_repository, MERGE, "old.py", blob)
    result = select_python_scope(file, SNAPSHOT, "LEFT", source)
    assert (result.path, result.revision, result.repository_id, result.changed_lines) == (
        "old.py",
        MERGE,
        1,
        (7,),
    )
    assert [item.name for item in result.changed_functions] == ["changed"]
