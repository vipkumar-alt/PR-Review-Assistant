"""Select Python review scope from pinned source without importing repository code."""

from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from app.services.changed_files import ChangedFile
from app.services.context_discovery import DiscoveryResult
from app.services.diff import map_patch
from app.services.snapshots import PullRequestSnapshot
from app.services.source_blobs import SourceResult, SourceSide, source_target

_SKIP_PARTS = frozenset(
    {"vendor", "vendored", "node_modules", "build", "dist", ".venv", "venv", "__pycache__"}
)
_GENERATED_MARKERS = ("@generated", "automatically generated", "auto-generated", "do not edit")


@dataclass(frozen=True, slots=True)
class Definition:
    name: str
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class RelatedPath:
    path: str
    reason: Literal["import", "test"]


@dataclass(frozen=True, slots=True)
class PythonScope:
    path: str
    side: SourceSide
    revision: str
    repository_id: int
    status: Literal["available", "skipped"]
    reason: str | None
    changed_lines: tuple[int, ...] = ()
    changed_functions: tuple[Definition, ...] = ()
    local_helpers: tuple[Definition, ...] = ()
    related_paths: tuple[RelatedPath, ...] = ()
    related_scope_incomplete: bool = False


def select_python_scope(
    file: ChangedFile,
    snapshot: PullRequestSnapshot,
    side: SourceSide,
    source: SourceResult,
    discoveries: tuple[DiscoveryResult, ...] = (),
    *,
    max_source_bytes: int = 100_000,
    max_related: int = 20,
) -> PythonScope:
    """Select changed definitions and bounded, discovered import/test candidates.

    Results are heuristics, not a call graph or a claim of repository-wide coverage.
    Discovery results must come from the trusted snapshot capture pipeline.
    """
    if not 1 <= max_source_bytes <= 1_000_000 or not 1 <= max_related <= 100:
        raise ValueError("invalid scope budget")
    repo, revision, path, present = source_target(snapshot, file, side)

    def skipped(reason: str) -> PythonScope:
        return PythonScope(path, side, revision, repo.id, "skipped", reason)

    if not present:
        return skipped("not_present")
    if not path.endswith(".py"):
        return skipped("unsupported_language")
    if any(part.casefold() in _SKIP_PARTS for part in path.split("/")) or path.endswith("_pb2.py"):
        return skipped("generated_or_vendor")
    if source.repository != repo or source.revision != revision or source.path != path:
        raise ValueError("source does not belong to captured file side")
    if source.status != "available" or source.blob is None:
        return skipped(source.status if source.status != "available" else "invalid_source")
    blob = source.blob
    data = blob.text.encode("utf-8")
    if (
        blob.repository != repo
        or blob.revision != revision
        or blob.path != path
        or blob.byte_count != len(data)
        or hashlib.sha256(data).hexdigest() != blob.content_sha256
        or hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
        != blob.blob_sha
        or (side == "RIGHT" and blob.blob_sha != file.sha)
    ):
        raise ValueError("source failed identity or integrity validation")
    if len(data) > max_source_bytes:
        return skipped("oversized")
    if any(
        marker in "\n".join(blob.text.split("\n")[:5]).casefold() for marker in _GENERATED_MARKERS
    ):
        return skipped("generated_or_vendor")
    patch = map_patch(file, snapshot)
    if patch.status != "complete":
        return skipped("patch_" + patch.status)
    lines = tuple(sorted(loc.line for loc in patch.locations if loc.side == side))
    source_lines = blob.text.split("\n") if blob.text else []
    if source_lines and source_lines[-1] == "":
        source_lines.pop()
    if any(line > len(source_lines) for line in lines):
        return skipped("patch_source_mismatch")
    prefix = "+" if side == "RIGHT" else "-"
    patch_text = [line[1:] for line in (file.patch or "").split("\n") if line.startswith(prefix)]
    side_locations = [loc for loc in patch.locations if loc.side == side]
    if len(patch_text) != len(side_locations) or any(
        source_lines[loc.line - 1] != text
        for loc, text in zip(side_locations, patch_text, strict=True)
    ):
        return skipped("patch_source_mismatch")
    try:
        module = ast.parse(blob.text)
        nodes = list(ast.walk(module))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return skipped("invalid_python")
    if len(nodes) > 20_000:
        return skipped("syntax_tree_limit")
    functions = [node for node in nodes if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]

    def definition(node: ast.FunctionDef | ast.AsyncFunctionDef) -> Definition:
        start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        return Definition(node.name, start, node.end_lineno or node.lineno)

    changed_nodes = [
        node
        for node in functions
        if any(definition(node).start_line <= line <= definition(node).end_line for line in lines)
    ]
    changed = tuple(
        sorted((definition(node) for node in changed_nodes), key=lambda item: item.start_line)
    )
    calls = {
        node.func.id
        for fn in changed_nodes
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    helpers = tuple(
        sorted(
            (
                definition(node)
                for node in functions
                if node.name in calls and node not in changed_nodes
            ),
            key=lambda item: item.start_line,
        )
    )
    available: set[str] = set()
    incomplete = not discoveries
    for discovery in discoveries:
        if discovery.repository != repo or discovery.revision != revision:
            raise ValueError("discovery does not belong to captured file side")
        incomplete |= discovery.truncated or discovery.status != "available"
        if discovery.status == "available":
            available.update(item.path for item in discovery.paths if item.kind == "file")
    imported: set[str] = set()
    parent = list(PurePosixPath(path).parent.parts)
    if parent == ["."]:
        parent = []
    for node in nodes:
        if isinstance(node, ast.Import):
            imported.update(alias.name.replace(".", "/") + ".py" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > len(parent) + 1:
                continue
            root = parent[: max(0, len(parent) - node.level + 1)] if node.level else []
            module_parts = node.module.split(".") if node.module else []
            base = root + module_parts
            if base:
                imported.add("/".join(base) + ".py")
            for alias in node.names:
                if alias.name != "*":
                    imported.add("/".join(base + [alias.name]) + ".py")
    stem = PurePosixPath(path).stem
    test_names = {f"test_{stem}.py", f"{stem}_test.py"}
    related = [RelatedPath(item, "import") for item in sorted(available & imported) if item != path]
    related += [
        RelatedPath(item, "test")
        for item in sorted(available)
        if PurePosixPath(item).name in test_names and item != path and item not in imported
    ]
    return PythonScope(
        path,
        side,
        revision,
        repo.id,
        "available",
        None,
        lines,
        changed,
        helpers,
        tuple(related[:max_related]),
        incomplete or len(related) > max_related,
    )
