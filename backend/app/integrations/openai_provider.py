"""LangChain OpenAI adapter; tools are proposals and are never executed here."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI

from app.config import Settings
from app.graph.contracts import ReviewOutput
from app.integrations.model_provider import (
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ToolRequest,
    ValidatedModelProvider,
)

_CONTEXT_SCHEMA = ToolRequest.model_json_schema()
_CONTEXT_SCHEMA["properties"].pop("call_id")
_CONTEXT_SCHEMA["required"].remove("call_id")
_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "request_context",
            "description": "Request bounded read-only context",
            "parameters": _CONTEXT_SCHEMA,
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_review",
            "description": "Return structured review candidates or an explicit no-findings result",
            "parameters": ReviewOutput.model_json_schema(),
        },
    },
]


def estimate_openai_input_allowance(request: ModelRequest) -> int:
    """Conservative byte-based allowance; provider framing remains an estimate.

    Includes every message, tool-call argument, and submitted tool schema. It
    reserves one token per UTF-8 byte plus a fixed and per-message margin; this
    is not a provider token-counting guarantee for unknown model versions.
    """
    payload = {
        "messages": [message.model_dump(mode="json") for message in request.messages],
        "tools": _TOOLS,
        "tool_choice": "required",
    }
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + (
        4096 + 64 * len(request.messages)
    )


class OpenAIModelProvider(ValidatedModelProvider):
    """Use configured ChatOpenAI without SDK retries, raw logging, or tool execution."""

    def __init__(self, model: ChatOpenAI) -> None:
        self._model = model
        super().__init__(self._invoke)

    @classmethod
    def from_settings(cls, settings: Settings) -> OpenAIModelProvider:
        model = ChatOpenAI(model=settings.llm_model, api_key=settings.openai_api_key, max_retries=0)
        return cls(model)

    async def _invoke(self, request: ModelRequest) -> bytes:
        messages: list[BaseMessage] = []
        for item in request.messages:
            if item.role == "system":
                messages.append(SystemMessage(content=item.content))
            elif item.role == "user":
                messages.append(HumanMessage(content=item.content))
            elif item.role == "tool":
                assert item.tool_call_id is not None
                messages.append(ToolMessage(content=item.content, tool_call_id=item.tool_call_id))
            else:
                calls: list[dict[str, Any]] = [
                    {
                        "name": "request_context",
                        "args": call.model_dump(exclude={"call_id"}),
                        "id": call.call_id,
                        "type": "tool_call",
                    }
                    for call in item.tool_calls
                ]
                messages.append(AIMessage(content=item.content, tool_calls=calls))
        bound = self._model.bind_tools(_TOOLS, tool_choice="required").bind(
            max_tokens=request.max_output_tokens
        )
        reply = await bound.ainvoke(messages)
        if not isinstance(reply, AIMessage) or reply.invalid_tool_calls or not reply.tool_calls:
            raise ValueError("invalid model response")
        if reply.usage_metadata is None:
            raise ValueError("model usage is unavailable")
        usage = ModelUsage(
            input_tokens=reply.usage_metadata["input_tokens"],
            output_tokens=reply.usage_metadata["output_tokens"],
            estimated=False,
        )
        final = [call for call in reply.tool_calls if call["name"] == "submit_review"]
        if final:
            if len(reply.tool_calls) != 1:
                raise ValueError("final output cannot be combined with tool calls")
            output = ReviewOutput.model_validate_json(json.dumps(final[0]["args"]))
            result = ModelResponse(output=output, usage=usage)
        else:
            calls_out = []
            for call in reply.tool_calls:
                if call["name"] != "request_context" or not call.get("id"):
                    raise ValueError("unknown or invalid model tool call")
                arguments = {**call["args"], "call_id": call["id"]}
                calls_out.append(ToolRequest.model_validate_json(json.dumps(arguments)))
            result = ModelResponse(tool_calls=tuple(calls_out), usage=usage)
        return result.model_dump_json().encode()
