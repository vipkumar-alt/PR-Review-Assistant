"""Unified-diff fixture coverage for real old/new locations and incomplete patches."""

from __future__ import annotations

import pytest

from app.services.changed_files import ChangedFile
from app.services.diff import map_patch
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot

BASE, HEAD, MERGE = "a" * 40, "b" * 40, "c" * 40


def snapshot() -> PullRequestSnapshot:
    return PullRequestSnapshot(
        pull_number=1,
        base_repository=RepositorySnapshot(id=11, owner="upstream", name="project"),
        head_repository=RepositorySnapshot(id=22, owner="fork", name="project"),
        base_sha=BASE,
        merge_base_sha=MERGE,
        head_sha=HEAD,
        changed_files=1,
    )


def changed(
    patch: str | None,
    *,
    status: str = "modified",
    additions: int = 1,
    deletions: int = 1,
    previous: str | None = None,
) -> ChangedFile:
    return ChangedFile.model_validate(
        {
            "filename": "new.py",
            "previous_filename": previous,
            "status": status,
            "sha": "d" * 40,
            "additions": additions,
            "deletions": deletions,
            "patch": patch,
        }
    )


def test_modification_and_rename_map_to_real_sides_and_repositories() -> None:
    patch = "@@ -4,3 +4,3 @@ def f():\n context\n-old\n+new\n tail"
    result = map_patch(changed(patch, status="renamed", previous="old.py"), snapshot())
    assert result.status == "complete"
    assert [
        (loc.path, loc.side, loc.line, loc.revision, loc.repository_id) for loc in result.locations
    ] == [("old.py", "LEFT", 5, MERGE, 11), ("new.py", "RIGHT", 5, HEAD, 22)]
    assert result.supports_range("old.py", "LEFT", 5, 5)
    assert result.supports_range("new.py", "RIGHT", 5, 5)
    assert not result.supports_range("new.py", "RIGHT", 4, 5)
    assert not result.supports_range("old.py", "RIGHT", 5, 5)


def test_added_and_deleted_files_map_only_to_existing_side() -> None:
    added = map_patch(
        changed("@@ -0,0 +1,2 @@\n+first\n+second", status="added", additions=2, deletions=0),
        snapshot(),
    )
    removed = map_patch(
        changed("@@ -1,2 +0,0 @@\n-first\n-second", status="removed", additions=0, deletions=2),
        snapshot(),
    )
    assert [(loc.side, loc.line) for loc in added.locations] == [("RIGHT", 1), ("RIGHT", 2)]
    assert [(loc.side, loc.line) for loc in removed.locations] == [("LEFT", 1), ("LEFT", 2)]
    assert added.supports_range("new.py", "RIGHT", 1, 2)
    assert removed.supports_range("new.py", "LEFT", 1, 2)


def test_unrelated_previous_path_is_not_used_for_modified_file() -> None:
    result = map_patch(changed("@@ -1 +1 @@\n-old\n+new", previous="unrelated.py"), snapshot())
    assert result.status == "complete"
    assert result.locations[0].path == "new.py"


def test_copy_without_old_path_cannot_anchor_deletions() -> None:
    result = map_patch(changed("@@ -1 +1 @@\n-old\n+new", status="copied"), snapshot())
    assert result.status == "incomplete"
    assert not result.locations


def test_multiple_hunks_and_no_newline_markers() -> None:
    patch = (
        "@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n"
        "\\ No newline at end of file\n@@ -4,0 +5,1 @@\n+more"
    )
    result = map_patch(changed(patch, additions=2), snapshot())
    assert result.status == "complete"
    assert [(loc.side, loc.line, loc.hunk) for loc in result.locations] == [
        ("LEFT", 1, 1),
        ("RIGHT", 1, 1),
        ("RIGHT", 5, 2),
    ]
    assert not result.supports_range("new.py", "RIGHT", 1, 5)


def test_zero_length_hunk_uses_boundary_after_the_named_line() -> None:
    patch = "@@ -1,2 +1,2 @@\n-old\n+new\n context\n@@ -2,0 +3,1 @@\n+extra"
    result = map_patch(changed(patch, additions=2, deletions=1), snapshot())
    assert result.status == "complete"
    assert [(loc.side, loc.line) for loc in result.locations] == [
        ("LEFT", 1),
        ("RIGHT", 1),
        ("RIGHT", 3),
    ]


@pytest.mark.parametrize(
    ("patch", "additions", "deletions"),
    [
        ("", 1, 1),
        ("@@ -1,2 +1,2 @@\n-old\n+new", 1, 1),
        ("@@ -1 +1 @@\n-old\n+new", 2, 1),
        ("@@ -1 +1 @@\n-old\n+new\n+extra", 2, 1),
        ("@@ -1 +1 @@\n-old\n+new\n@@ -1 +1 @@\n-old\n+new", 2, 2),
        ("@@ -0 +1 @@\n-old\n+new", 1, 1),
        (
            "@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file\n\\ No newline at end of file",
            1,
            1,
        ),
        ("@@ -" + "9" * 5000 + " +1 @@\n-old\n+new", 1, 1),
        ("not a patch", 1, 1),
    ],
)
def test_malformed_truncated_or_metadata_inconsistent_patch_has_no_locations(
    patch: str, additions: int, deletions: int
) -> None:
    result = map_patch(changed(patch, additions=additions, deletions=deletions), snapshot())
    assert result.status == "incomplete"
    assert result.reason
    assert not result.locations
    assert not result.supports_range("new.py", "RIGHT", 1, 1)


def test_missing_patch_is_explicit_and_cannot_support_a_location() -> None:
    result = map_patch(changed(None), snapshot())
    assert result.status == "missing"
    assert not result.locations
    assert not result.supports_range("new.py", "RIGHT", 1, 1)
