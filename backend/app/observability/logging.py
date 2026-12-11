"""Structured local logging that redacts credential-like values."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import structlog

_SENSITIVE_MARKERS = ("authorization", "credential", "password", "secret", "token", "api_key")


def redact(value: Any) -> Any:
    """Return a recursively redacted copy suitable for logs or errors."""

    if isinstance(value, Mapping):
        return {
            key: (
                "[REDACTED]"
                if any(marker in key.lower() for marker in _SENSITIVE_MARKERS)
                else redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    return value


def configure_logging() -> None:
    """Configure JSON structured logging without source or credential payloads."""

    logging.basicConfig(format="%(message)s", level=logging.INFO)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            lambda _logger, _method, event_dict: redact(event_dict),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        cache_logger_on_first_use=True,
    )
