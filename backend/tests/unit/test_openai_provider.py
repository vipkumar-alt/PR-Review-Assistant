"""OpenAI adapter protocol checks using an in-process fake model."""

import json

import httpx
import pytest
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from pydantic import ValidationError

from app.integrations.model_provider import (
    ModelProviderError,
    ModelRequest,
    ProviderMessage,
)
from app.integrations.openai_provider import OpenAIModelProvider, estimate_openai_input_allowance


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
    assert estimate_openai_input_allowance(short) > 4096
    assert estimate_openai_input_allowance(long) > estimate_openai_input_allowance(short)


@pytest.mark.asyncio
async def test_output_and_usage_are_returned_without_live_calls() -> None:
    fake = FakeChat(response("submit_review", {"outcome": "no_findings", "findings": []}))
    result = await OpenAIModelProvider(fake).review(request())
    assert result.output is not None and result.output.outcome == "no_findings"
    assert result.usage.input_tokens == 10 and result.usage.output_tokens == 5
    assert fake.options == {"tool_choice": "required", "max_tokens": 100}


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
    result = await OpenAIModelProvider(fake).review(request())
    call = result.tool_calls[0]
    assert call.call_id == "call-1" and call.path == "src/a.py"
    history = (
        ProviderMessage(role="user", content="review"),
        ProviderMessage(role="assistant", content="", tool_calls=(call,)),
        ProviderMessage(role="tool", content="code", tool_call_id=call.call_id),
    )
    await OpenAIModelProvider(fake).review(request(history))
    assert fake.messages[-1].tool_call_id == "call-1"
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
        await OpenAIModelProvider(fake).review(request())
    fake.reply = AIMessage(
        content="",
        tool_calls=[
            {"name": "submit_review", "args": {"outcome": "no_findings", "findings": []}, "id": "a"}
        ],
    )
    with pytest.raises(ModelProviderError):
        await OpenAIModelProvider(fake).review(request())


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
        result = await OpenAIModelProvider(model).review(request())
    assert result.output is not None and result.output.outcome == "no_findings"
    assert result.usage.output_tokens == 5
    assert seen[0]["max_completion_tokens"] == 100
    assert {tool["function"]["name"] for tool in seen[0]["tools"]} == {
        "request_context",
        "submit_review",
    }
