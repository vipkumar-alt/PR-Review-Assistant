"""Runtime-only interface for a bounded structured-review model adapter."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal, Protocol

from pydantic import Field, field_validator, model_validator

from app.graph.contracts import Contract, ReviewOutput
from app.services.changed_files import _validate_relative_path


class ProviderMessage(Contract):
    """Model input text is transient; never put this object in graph state."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(max_length=500_000, repr=False)
    tool_call_id: str | None = Field(default=None, max_length=200)
    tool_calls: tuple[ToolRequest, ...] = Field(default=(), max_length=20)


class ModelRequest(Contract):
    messages: tuple[ProviderMessage, ...] = Field(min_length=1, max_length=100)
    max_output_tokens: int = Field(ge=1)
    timeout_seconds: int = Field(ge=1)

    @model_validator(mode="after")
    def paired_tool_history(self) -> ModelRequest:
        pending: set[str] = set()
        for message in self.messages:
            if message.role == "tool":
                if (
                    not message.tool_call_id
                    or message.tool_call_id not in pending
                    or message.tool_calls
                ):
                    raise ValueError("tool response has no matching call")
                pending.remove(message.tool_call_id)
            else:
                if pending or message.tool_call_id is not None:
                    raise ValueError("tool calls and results must remain paired")
                if message.tool_calls and message.role != "assistant":
                    raise ValueError("only assistant messages can propose tools")
                pending = {call.call_id for call in message.tool_calls}
                if len(pending) != len(message.tool_calls):
                    raise ValueError("duplicate tool call ID")
        if pending:
            raise ValueError("missing tool results")
        return self


class ModelUsage(Contract):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    estimated: bool


class ToolRequest(Contract):
    """A proposal only; the application must authorize every requested read."""

    call_id: str = Field(min_length=1, max_length=200)
    name: Literal["list_tree", "read_file", "find_related_paths", "search_cached_code"]
    path: str | None = Field(default=None, max_length=4096)
    query: str | None = Field(default=None, min_length=1, max_length=200)
    side: Literal["LEFT", "RIGHT"]
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str | None) -> str | None:
        return None if value is None or value == "" else _validate_relative_path(value)

    @model_validator(mode="after")
    def valid_arguments(self) -> ToolRequest:
        if self.name == "read_file":
            if not self.path or self.start_line is None or self.end_line is None:
                raise ValueError("read_file requires a path and line range")
            if self.end_line < self.start_line or self.end_line - self.start_line >= 200:
                raise ValueError("invalid read range")
        elif self.start_line is not None or self.end_line is not None:
            raise ValueError("line ranges are only supported for read_file")
        if self.name in {"find_related_paths", "search_cached_code"} and not self.query:
            raise ValueError("search requires a query")
        return self


class ModelResponse(Contract):
    output: ReviewOutput | None = None
    tool_calls: tuple[ToolRequest, ...] = Field(default=(), max_length=20)
    usage: ModelUsage

    @model_validator(mode="after")
    def valid_result(self) -> ModelResponse:
        if (self.output is None) == (not self.tool_calls):
            raise ValueError("response must contain output or tool calls")
        if len({call.call_id for call in self.tool_calls}) != len(self.tool_calls):
            raise ValueError("tool call IDs must be unique")
        return self


class ModelProvider(Protocol):
    async def review(self, request: ModelRequest) -> ModelResponse:
        """Return validated candidates or raise a sanitized domain error."""
        ...


ModelFailureKind = Literal[
    "authentication",
    "permission",
    "model_unavailable",
    "rate_limited",
    "request_rejected",
    "provider_unavailable",
    "timeout",
    "invalid_response",
    "provider_error",
]


class ModelProviderError(RuntimeError):
    """A sanitized provider failure, without model output or credentials."""

    def __init__(self, message: str, *, kind: ModelFailureKind = "provider_error") -> None:
        super().__init__(message)
        self.kind = kind


class ValidatedModelProvider:
    """Bound and validate an injected asynchronous model transport.

    The transport is supplied as a runtime dependency. It must enforce the
    provider's output token limit and return the model response as JSON bytes.
    Production graph code must account for every invocation and its usage.
    """

    def __init__(
        self,
        transport: Callable[[ModelRequest], Awaitable[bytes]],
        *,
        max_response_bytes: int = 1_000_000,
    ) -> None:
        if max_response_bytes < 1:
            raise ValueError("response limit must be positive")
        self._transport = transport
        self._max_response_bytes = max_response_bytes

    async def review(self, request: ModelRequest) -> ModelResponse:
        try:
            async with asyncio.timeout(request.timeout_seconds):
                raw = await self._transport(request)
        except TimeoutError:
            raise ModelProviderError("model request timed out", kind="timeout") from None
        except ModelProviderError as exc:
            raise ModelProviderError("model request failed", kind=exc.kind) from None
        except ValueError:
            raise ModelProviderError(
                "model returned invalid output", kind="invalid_response"
            ) from None
        except Exception:
            raise ModelProviderError("model request failed") from None
        if not isinstance(raw, bytes) or len(raw) > self._max_response_bytes:
            raise ModelProviderError(
                "model response exceeds limit or is invalid", kind="invalid_response"
            )
        try:
            response = ModelResponse.model_validate_json(raw)
        except ValueError:
            raise ModelProviderError(
                "model returned invalid output", kind="invalid_response"
            ) from None
        if response.usage.output_tokens > request.max_output_tokens:
            raise ModelProviderError(
                "model output exceeded the requested token limit", kind="invalid_response"
            )
        return response
