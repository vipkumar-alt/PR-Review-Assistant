"""Map a GitHub unified patch to snapshot-pinned changed-line locations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app.services.changed_files import ChangedFile
from app.services.snapshots import PullRequestSnapshot

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)\Z")
_NO_NEWLINE = r"\ No newline at end of file"
_MAX_LINE = 2**31 - 1
DiffSide = Literal["LEFT", "RIGHT"]
PatchStatus = Literal["complete", "missing", "incomplete"]


@dataclass(frozen=True, slots=True)
class ChangedLocation:
    """One changed line tied to its actual repository, revision, path, and side."""

    path: str
    side: DiffSide
    line: int
    revision: str
    repository_id: int
    hunk: int


@dataclass(frozen=True, slots=True)
class PatchMap:
    """Changed locations are usable only when patch metadata is consistent."""

    status: PatchStatus
    reason: str | None
    locations: tuple[ChangedLocation, ...] = ()

    def supports_range(self, path: str, side: DiffSide, start: int, end: int) -> bool:
        """Check that every line in an inclusive range is changed in one hunk."""
        if self.status != "complete" or start < 1 or end < start:
            return False
        matching = {
            loc.line: loc.hunk for loc in self.locations if loc.path == path and loc.side == side
        }
        if end - start + 1 > len(matching):
            return False
        hunks = {matching.get(line) for line in range(start, end + 1)}
        return None not in hunks and len(hunks) == 1


def map_patch(file: ChangedFile, snapshot: PullRequestSnapshot) -> PatchMap:
    """Validate hunk structure and map additions/deletions to captured revisions.

    GitHub's per-file patch does not carry an explicit completeness flag. We
    treat a patch as complete only if all hunk counts and PR file totals match;
    this is a consistency check, not independent proof of the source content.
    Missing or inconsistent patches yield no usable locations.
    """
    if file.patch is None:
        return PatchMap("missing", "GitHub did not provide a patch")
    if not file.patch:
        return PatchMap("incomplete", "patch contains no hunks")
    if (file.status == "added" and file.deletions) or (file.status == "removed" and file.additions):
        return PatchMap("incomplete", "file status conflicts with changed-line counts")
    if file.status == "copied" and file.deletions and file.previous_filename is None:
        return PatchMap("incomplete", "copied file has no old path for deleted lines")
    lines = file.patch.split("\n")
    if lines[-1] == "":
        lines.pop()
    locations: list[ChangedLocation] = []
    additions = deletions = 0
    old_end = new_end = 0
    old_line = new_line = old_remaining = new_remaining = 0
    hunk = 0
    last_was_content = False
    old_path = (
        file.previous_filename
        if file.status in {"renamed", "copied"} and file.previous_filename is not None
        else file.filename
    )

    def invalid(reason: str) -> PatchMap:
        return PatchMap("incomplete", reason)

    for line in lines:
        if line.startswith("@@"):
            if hunk and (old_remaining or new_remaining):
                return invalid("hunk ended before its declared line counts")
            match = _HUNK.fullmatch(line)
            if match is None:
                return invalid("invalid hunk header")
            if any(part is not None and len(part) > 10 for part in match.groups()):
                return invalid("hunk range exceeds supported line numbers")
            values = [int(part) if part is not None else 1 for part in match.groups()]
            old_line, old_count, new_line, new_count = values
            # A zero-length unified-diff range names the line before the
            # insertion/deletion point, rather than the first affected line.
            old_start = old_line + (old_count == 0)
            new_start = new_line + (new_count == 0)
            if (
                max(values) > _MAX_LINE
                or old_start + old_count > _MAX_LINE + 1
                or new_start + new_count > _MAX_LINE + 1
                or (old_count > 0 and old_line == 0)
                or (new_count > 0 and new_line == 0)
                or (old_count == 0 and new_count == 0)
                or (hunk > 0 and (old_start < old_end or new_start < new_end))
            ):
                return invalid("invalid or overlapping hunk ranges")
            old_end, new_end = old_start + old_count, new_start + new_count
            old_remaining, new_remaining = old_count, new_count
            hunk += 1
            last_was_content = False
            continue
        if line == _NO_NEWLINE:
            if not last_was_content:
                return invalid("misplaced no-newline marker")
            last_was_content = False
            continue
        if not hunk or not line or line[0] not in " +-":
            return invalid("invalid or truncated patch line")
        prefix = line[0]
        if prefix in " -":
            if old_remaining <= 0:
                return invalid("hunk exceeds declared old-line count")
            if prefix == "-":
                locations.append(
                    ChangedLocation(
                        old_path,
                        "LEFT",
                        old_line,
                        snapshot.merge_base_sha,
                        snapshot.base_repository.id,
                        hunk,
                    )
                )
                deletions += 1
            old_line += 1
            old_remaining -= 1
        if prefix in " +":
            if new_remaining <= 0:
                return invalid("hunk exceeds declared new-line count")
            if prefix == "+":
                locations.append(
                    ChangedLocation(
                        file.filename,
                        "RIGHT",
                        new_line,
                        snapshot.head_sha,
                        snapshot.head_repository.id,
                        hunk,
                    )
                )
                additions += 1
            new_line += 1
            new_remaining -= 1
        last_was_content = True
    if not hunk or old_remaining or new_remaining:
        return invalid("patch ended before its declared hunk line counts")
    if additions != file.additions or deletions != file.deletions:
        return invalid("patch changed-line counts do not match GitHub metadata")
    return PatchMap("complete", None, tuple(locations))
