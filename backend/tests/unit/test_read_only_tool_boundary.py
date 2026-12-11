"""Untrusted model proposals cannot select hosts, revisions, or write actions."""

import pytest
from pydantic import ValidationError

from app.integrations.model_provider import ToolRequest
from app.services.initial_context import _ranges


@pytest.mark.parametrize(
    "path",
    [
        "../secrets",
        "/etc/passwd",
        "https://evil.test/code",
        "src/../../x",
        "src\\file.py",
        "src//file.py",
    ],
)
def test_rejects_untrusted_paths(path: str) -> None:
    with pytest.raises(ValidationError):
        ToolRequest(
            call_id="1", name="read_file", side="RIGHT", path=path, start_line=1, end_line=1
        )


@pytest.mark.parametrize("name", ["publish", "shell", "write_file", "fetch_url", "merge_pr"])
def test_rejects_injected_write_or_network_tools(name: str) -> None:
    with pytest.raises(ValidationError):
        ToolRequest.model_validate({"call_id": "1", "name": name, "side": "RIGHT"})


def test_rejects_model_supplied_revision_or_repository() -> None:
    for extra in ({"revision": "a" * 40}, {"repository": "evil/repo"}):
        with pytest.raises(ValidationError):
            ToolRequest.model_validate(
                {"call_id": "1", "name": "list_tree", "side": "RIGHT", **extra}
            )


def test_context_ranges_are_bounded_and_reject_invalid_input() -> None:
    assert _ranges(list(range(1, 202))) == [(1, 200), (201, 201)]
    for value in ([1, 1], [0], [True], ["1"]):
        with pytest.raises(ValueError):
            _ranges(value)
