"""Groq-compatible adapter protocol checks using an in-process fake model."""

import json

import httpx
import pytest
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from openai import APIStatusError
from pydantic import ValidationError

from app.integrations.groq_provider import GroqModelProvider, estimate_groq_input_allowance
from app.integrations.model_provider import (
    ModelProviderError,
    ModelRequest,
    ProviderMessage,
    ToolRequest,
)


class FakeChat:
    def __init__(self, reply: AIMessage) -> None:
        self.reply = reply
        self.options = {}
        self.messages = []

    def bind_tools(self, tools: object, **options: object) -> "FakeChat":
        self.tools = tools
        self.options.update(options)
        return self

    def bind(self, **options: object) -> "FakeChat":
        self.options.update(options)
        return self

    async def ainvoke(self, messages: list) -> AIMessage:
        self.messages = messages
        return self.reply


def request(messages: tuple[ProviderMessage, ...] | None = None) -> ModelRequest:
    return ModelRequest(
        messages=messages or (ProviderMessage(role="user", content="review"),),
        max_output_tokens=100,
        timeout_seconds=1,
    )


def response(name: str, args: dict, *, call_id: str = "call-1") -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id}],
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )


def test_input_allowance_counts_messages_and_tool_schema() -> None:
    short = request()
    long = request((ProviderMessage(role="user", content="é" * 100),))
    assert estimate_groq_input_allowance(short) > 2000
    assert estimate_groq_input_allowance(long) > estimate_groq_input_allowance(short)


def test_provider_uses_only_groq_endpoint_and_configured_key(settings, monkeypatch) -> None:
    captured = {}

    def fake_chat(**kwargs):
        captured.update(kwargs)
        return FakeChat(response("submit_review", {"outcome": "no_findings", "findings": []}))

    monkeypatch.setattr("app.integrations.groq_provider.ChatOpenAI", fake_chat)
    GroqModelProvider.from_settings(settings)
    assert captured["base_url"] == "https://api.groq.com/openai/v1"
    assert captured["api_key"] == settings.groq_api_key
    assert captured["model"] == settings.llm_model and captured["max_retries"] == 0


@pytest.mark.asyncio
async def test_output_and_usage_are_returned_without_live_calls() -> None:
    fake = FakeChat(response("submit_review", {"outcome": "no_findings", "findings": []}))
    result = await GroqModelProvider(fake).review(request())
    assert result.output is not None and result.output.outcome == "no_findings"
    assert result.usage.input_tokens == 10 and result.usage.output_tokens == 5
    assert fake.options == {"tool_choice": "required", "max_tokens": 100}


@pytest.mark.asyncio
async def test_context_continuation_offers_only_final_submission() -> None:
    call = ToolRequest(
        call_id="call-1",
        name="read_file",
        side="RIGHT",
        path="app/services/budget.py",
        start_line=1,
        end_line=30,
    )
    history = (
        ProviderMessage(role="system", content="review"),
        ProviderMessage(role="user", content="context"),
        ProviderMessage(role="assistant", content="", tool_calls=(call,)),
        ProviderMessage(role="tool", content="source", tool_call_id="call-1"),
    )
    fake = FakeChat(response("submit_review", {"outcome": "no_findings", "findings": []}))
    await GroqModelProvider(fake).review(
        ModelRequest(
            messages=history,
            max_output_tokens=2048,
            timeout_seconds=1,
        )
    )
    assert {tool["function"]["name"] for tool in fake.tools} == {"submit_review"}


@pytest.mark.asyncio
async def test_provider_accepts_json_string_tool_arguments() -> None:
    fake = FakeChat(
        AIMessage.model_construct(
            content="",
            tool_calls=[
                {
                    "name": "submit_review",
                    "args": '{"outcome":"no_findings","findings":[]}',
                    "id": "call-1",
                }
            ],
            invalid_tool_calls=[],
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
    )
    result = await GroqModelProvider(fake).review(request())
    assert result.output is not None
    assert result.output.outcome == "no_findings"


@pytest.mark.asyncio
async def test_provider_accepts_explicit_plain_text_no_findings() -> None:
    for content in (
        "No supported findings.",
        "No findings found",
        "No supported findings identified",
        "No issues found",
        "No bugs found",
    ):
        fake = FakeChat(
            AIMessage(
                content=content,
                tool_calls=[],
                usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            )
        )
        result = await GroqModelProvider(fake).review(request())
        assert result.output is not None
        assert result.output.outcome == "no_findings"


@pytest.mark.asyncio
async def test_provider_accepts_multiple_context_tool_calls() -> None:
    fake = FakeChat(
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "request_context",
                    "args": {
                        "name": "read_file",
                        "side": "RIGHT",
                        "path": "app/services/budget.py",
                        "start_line": 1,
                        "end_line": 30,
                    },
                    "id": "call-1",
                },
                {
                    "name": "request_context",
                    "args": {
                        "name": "find_related_paths",
                        "side": "RIGHT",
                        "query": "calculate_budget",
                    },
                    "id": "call-2",
                },
            ],
            usage_metadata={"input_tokens": 652, "output_tokens": 133, "total_tokens": 785},
        )
    )
    result = await GroqModelProvider(fake).review(
        ModelRequest(
            messages=(ProviderMessage(role="user", content="review"),),
            max_output_tokens=2048,
            timeout_seconds=1,
        )
    )
    assert len(result.tool_calls) == 2
    assert [call.call_id for call in result.tool_calls] == ["call-1", "call-2"]


@pytest.mark.asyncio
async def test_tool_proposals_and_paired_history() -> None:
    args = {
        "name": "read_file",
        "side": "RIGHT",
        "path": "src/a.py",
        "start_line": 1,
        "end_line": 2,
    }
    fake = FakeChat(response("request_context", args))
    result = await GroqModelProvider(fake).review(request())
    call = result.tool_calls[0]
    assert call.call_id == "call-1" and call.path == "src/a.py"
    history = (
        ProviderMessage(role="user", content="review"),
        ProviderMessage(role="assistant", content="", tool_calls=(call,)),
        ProviderMessage(role="tool", content="code", tool_call_id=call.call_id),
    )
    await GroqModelProvider(fake).review(request(history))
    assert fake.messages[-1].tool_call_id == "call-1"
    replayed_args = fake.messages[-2].tool_calls[0]["args"]
    assert replayed_args == {
        "name": "read_file",
        "path": "src/a.py",
        "side": "RIGHT",
        "start_line": 1,
        "end_line": 2,
    }
    with pytest.raises(ValidationError):
        request(history[:-1])
    with pytest.raises(ValidationError):
        request((ProviderMessage(role="tool", content="bad", tool_call_id="unknown"),))


@pytest.mark.asyncio
async def test_invalid_calls_or_missing_usage_fail_closed() -> None:
    fake = FakeChat(
        response(
            "request_context",
            {
                "name": "read_file",
                "side": "RIGHT",
                "path": "../secret",
                "start_line": 1,
                "end_line": 2,
            },
        )
    )
    with pytest.raises(ModelProviderError):
        await GroqModelProvider(fake).review(request())
    fake.reply = AIMessage(
        content="",
        tool_calls=[
            {"name": "submit_review", "args": {"outcome": "no_findings", "findings": []}, "id": "a"}
        ],
    )
    with pytest.raises(ModelProviderError):
        await GroqModelProvider(fake).review(request())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,kind",
    [
        (401, "authentication"),
        (403, "permission"),
        (404, "model_unavailable"),
        (429, "rate_limited"),
        (400, "request_rejected"),
        (503, "provider_unavailable"),
    ],
)
async def test_groq_failures_are_classified_without_provider_text(status, kind, caplog) -> None:
    class FailingChat(FakeChat):
        async def ainvoke(self, messages):
            response = httpx.Response(status, request=httpx.Request("POST", "https://api.groq.com"))
            raise APIStatusError(
                "secret provider response",
                response=response,
                body={
                    "type": "invalid_request_error",
                    "code": "tool_use_failed",
                    "failed_generation": "secret code",
                    "secret": "hidden",
                },
            )

    with caplog.at_level("WARNING", logger="app.integrations.groq_provider"):
        with pytest.raises(ModelProviderError) as exc:
            await GroqModelProvider(FailingChat(response("submit_review", {}))).review(request())
    assert exc.value.kind == kind
    assert "secret" not in str(exc.value)
    assert f"status={status}" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "code=tool_use_failed" in caplog.text
    assert "secret" not in caplog.text
    assert "hidden" not in caplog.text


@pytest.mark.asyncio
async def test_installed_chatopenai_sends_bounded_fake_http_request() -> None:
    seen = []

    async def fake_http(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": "fake-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_review",
                                        "arguments": '{"outcome":"no_findings","findings":[]}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_http)) as client:
        model = ChatOpenAI(
            model="fake-model", api_key="test-key", max_retries=0, http_async_client=client
        )
        result = await GroqModelProvider(model).review(request())
    assert result.output is not None and result.output.outcome == "no_findings"
    assert result.usage.output_tokens == 5
    assert seen[0]["max_completion_tokens"] == 100
    assert {tool["function"]["name"] for tool in seen[0]["tools"]} == {
        "request_context",
        "submit_review",
    }
