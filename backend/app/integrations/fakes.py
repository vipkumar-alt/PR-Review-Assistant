"""Deterministic fake integrations reserved for automated tests."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

from app.integrations.model_provider import ModelProviderError, ModelRequest, ModelResponse


@dataclass(frozen=True)
class FakeModel:
    """A test-only stand-in that never contacts a model provider."""

    model_name: str = "fake-model"

    async def is_available(self) -> bool:
        return True


class ScriptedModelProvider:
    """Deterministic response sequence; never retains requests or calls a network."""

    def __init__(self, responses: Iterable[ModelResponse]) -> None:
        self._responses = deque(responses)

    async def review(self, request: ModelRequest) -> ModelResponse:
        if not self._responses:
            raise ModelProviderError("fake model response sequence exhausted")
        response = self._responses.popleft()
        if response.usage.output_tokens > request.max_output_tokens:
            raise ModelProviderError("fake model output exceeded the requested token limit")
        return response


@dataclass(frozen=True)
class FakeGitHubClient:
    """A test-only stand-in that never contacts GitHub."""

    async def is_available(self) -> bool:
        return True
