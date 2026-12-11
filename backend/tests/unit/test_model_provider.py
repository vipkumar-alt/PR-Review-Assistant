"""Deterministic model transport tests; no live provider calls."""

import asyncio

import pytest

from app.graph.contracts import ReviewOutput
from app.integrations.fakes import ScriptedModelProvider
from app.integrations.model_provider import (
    ModelProviderError,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ProviderMessage,
    ToolRequest,
    ValidatedModelProvider,
)


def request() -> ModelRequest:
    return ModelRequest(
        messages=(ProviderMessage(role="user", content="review"),),
        max_output_tokens=20,
        timeout_seconds=1,
    )


def response() -> ModelResponse:
    return ModelResponse(
        output=ReviewOutput(outcome="no_findings", findings=()),
        usage=ModelUsage(input_tokens=5, output_tokens=2, estimated=False),
    )


@pytest.mark.asyncio
async def test_fake_returns_scripted_tool_and_structured_outputs() -> None:
    tool = ModelResponse(
        tool_calls=(
            ToolRequest(
                call_id="one",
                name="read_file",
                side="RIGHT",
                path="src/a.py",
                start_line=1,
                end_line=2,
            ),
        ),
        usage=ModelUsage(input_tokens=10, output_tokens=8, estimated=True),
    )
    fake = ScriptedModelProvider([tool, response()])
    assert (await fake.review(request())).tool_calls[0].path == "src/a.py"
    assert (await fake.review(request())).output == response().output
    with pytest.raises(ModelProviderError, match="exhausted"):
        await fake.review(request())


@pytest.mark.asyncio
async def test_transport_validates_output_and_usage() -> None:
    calls = 0

    async def transport(value: ModelRequest) -> bytes:
        nonlocal calls
        calls += 1
        assert value.max_output_tokens == 20
        return response().model_dump_json().encode()

    result = await ValidatedModelProvider(transport).review(request())
    assert result.output == response().output and result.usage.input_tokens == 5
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", [b"not json", b'{"output":{"outcome":"findings","findings":[]}}', b"x" * 100]
)
async def test_invalid_or_oversized_response_is_sanitized(raw: bytes) -> None:
    async def transport(value: ModelRequest) -> bytes:
        return raw

    with pytest.raises(ModelProviderError) as error:
        await ValidatedModelProvider(transport, max_response_bytes=50).review(request())
    assert raw.decode(errors="ignore") not in str(error.value)


@pytest.mark.asyncio
async def test_provider_failures_and_timeout_do_not_expose_details() -> None:
    async def failing(value: ModelRequest) -> bytes:
        raise RuntimeError("secret-provider-response")

    async def slow(value: ModelRequest) -> bytes:
        await asyncio.sleep(2)
        return b"{}"

    with pytest.raises(ModelProviderError) as error:
        await ValidatedModelProvider(failing).review(request())
    assert "secret-provider-response" not in str(error.value)
    with pytest.raises(ModelProviderError, match="timed out"):
        await ValidatedModelProvider(slow).review(request())


@pytest.mark.asyncio
async def test_output_budget_checked_for_fake_and_adapter() -> None:
    excessive = ModelResponse(
        output=ReviewOutput(outcome="no_findings", findings=()),
        usage=ModelUsage(input_tokens=5, output_tokens=21, estimated=False),
    )

    async def transport(value: ModelRequest) -> bytes:
        return excessive.model_dump_json().encode()

    for provider in (ScriptedModelProvider([excessive]), ValidatedModelProvider(transport)):
        with pytest.raises(ModelProviderError, match="token limit"):
            await provider.review(request())
