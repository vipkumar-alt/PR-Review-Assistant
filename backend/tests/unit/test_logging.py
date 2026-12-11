from __future__ import annotations

from app.observability.logging import redact


def test_redact_removes_nested_credentials() -> None:
    payload = {"authorization": "Bearer private", "nested": {"api_key": "private", "safe": 1}}

    assert redact(payload) == {
        "authorization": "[REDACTED]",
        "nested": {"api_key": "[REDACTED]", "safe": 1},
    }
