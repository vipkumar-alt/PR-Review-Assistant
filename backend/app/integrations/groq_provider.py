"""Groq adapter over its OpenAI-compatible API; tools remain read-only proposals."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError, APITimeoutError

from app.config import Settings
from app.graph.contracts import ReviewOutput
from app.integrations.model_provider import (
    ModelFailureKind,
    ModelProviderError,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ToolRequest,
    ValidatedModelProvider,
)

_LOGGER = logging.getLogger(__name__)

_SOURCE_LOCATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "repository_id": {"type": "integer", "minimum": 1},
        "revision": {"type": "string", "description": "40-char hex git SHA from context"},
        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
        "side": {"type": "string", "enum": ["LEFT", "RIGHT"]},
        "start_line": {"type": "integer", "minimum": 1},
        "end_line": {"type": "integer", "minimum": 1},
    },
    "required": ["repository_id", "revision", "path", "side", "start_line", "end_line"],
}

_CANDIDATE_FINDING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "category": {
            "type": "string",
            "enum": ["correctness", "security", "maintainability", "performance"],
        },
        "severity": {"type": "string", "enum": ["high", "medium", "low"]},
        "title": {"type": "string", "minLength": 1, "maxLength": 300},
        "explanation": {"type": "string", "minLength": 1, "maxLength": 4000},
        "failure_scenario": {"type": "string", "minLength": 1, "maxLength": 4000},
        "suggested_fix": {"type": "string", "minLength": 1, "maxLength": 4000},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "confidence_rationale": {"type": "string", "minLength": 1, "maxLength": 2000},
        "location": _SOURCE_LOCATION_SCHEMA,
        "evidence": {
            "type": "array",
            "minItems": 1,
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "source": _SOURCE_LOCATION_SCHEMA,
                    "content_sha256": {
                        "type": "string",
                        "description": "64-char hex sha256 from context",
                    },
                },
                "required": ["source", "content_sha256"],
            },
        },
    },
    "required": [
        "category",
        "severity",
        "title",
        "explanation",
        "failure_scenario",
        "suggested_fix",
        "confidence",
        "confidence_rationale",
        "location",
        "evidence",
    ],
}

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "request_context",
            "description": (
                "Request bounded read-only context. read_file requires path, start_line, and "
                "end_line (end_line - start_line < 200); find_related_paths and "
                "search_cached_code require query; list_tree takes only name and side."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {
                        "type": "string",
                        "enum": [
                            "list_tree",
                            "read_file",
                            "find_related_paths",
                            "search_cached_code",
                        ],
                    },
                    "path": {"type": "string", "maxLength": 4096},
                    "query": {"type": "string", "maxLength": 200},
                    "side": {"type": "string", "enum": ["LEFT", "RIGHT"]},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["name", "side"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_review",
            "description": "Return structured review candidates or an explicit no-findings result",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "outcome": {
                        "type": "string",
                        "enum": ["findings", "no_findings"],
                    },
                    "findings": {
                        "type": "array",
                        "maxItems": 100,
                        "items": _CANDIDATE_FINDING_SCHEMA,
                    },
                },
                "required": ["outcome", "findings"],
            },
        },
    },
]

_SUBMIT_TOOLS = [_TOOLS[1]]


def estimate_groq_input_allowance(request: ModelRequest) -> int:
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
        2048 + 32 * len(request.messages)
    )


class GroqModelProvider(ValidatedModelProvider):
    """Use Groq's compatible endpoint without retries, raw logging, or tool execution."""

    def __init__(self, model: ChatOpenAI) -> None:
        self._model = model
        super().__init__(self._invoke)

    @classmethod
    def from_settings(cls, settings: Settings) -> GroqModelProvider:
        model = ChatOpenAI(
            model=settings.llm_model,
            api_key=settings.groq_api_key,
            base_url="https://api.groq.com/openai/v1",
            max_retries=0,
        )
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
                        "args": call.model_dump(exclude={"call_id"}, exclude_none=True),
                        "id": call.call_id,
                        "type": "tool_call",
                    }
                    for call in item.tool_calls
                ]
                messages.append(AIMessage(content=item.content, tool_calls=calls))
        has_context_history = any(
            item.role == "tool" or bool(item.tool_calls) for item in request.messages
        )
        bound = self._model.bind_tools(
            _SUBMIT_TOOLS if has_context_history else _TOOLS,
            tool_choice="required",
        ).bind(max_tokens=request.max_output_tokens)
        try:
            reply = await bound.ainvoke(messages)
        except APITimeoutError:
            raise ModelProviderError("model request timed out", kind="timeout") from None
        except APIConnectionError:
            raise ModelProviderError(
                "model provider unavailable", kind="provider_unavailable"
            ) from None
        except APIStatusError as exc:
            body = exc.body if isinstance(exc.body, dict) else {}
            nested = body.get("error")
            error_obj: dict[Any, Any] = nested if isinstance(nested, dict) else body
            raw_type = error_obj.get("type")
            raw_code = error_obj.get("code")
            error_type = raw_type if isinstance(raw_type, str) else None
            error_code = raw_code if isinstance(raw_code, str) else None
            _LOGGER.warning(
                "groq model request failed status=%s type=%s code=%s",
                exc.status_code,
                error_type,
                error_code,
            )
            kind: ModelFailureKind = {
                401: "authentication",
                403: "permission",
                404: "model_unavailable",
                429: "rate_limited",
            }.get(
                exc.status_code,
                "provider_unavailable" if exc.status_code >= 500 else "request_rejected",
            )  # type: ignore[assignment]
            raise ModelProviderError("model request rejected", kind=kind) from None
        if not isinstance(reply, AIMessage) or reply.invalid_tool_calls:
            _LOGGER.warning("groq model invalid response reason=invalid_tool_calls")
            raise ValueError("invalid model response")
        if reply.usage_metadata is None:
            _LOGGER.warning("groq model invalid response reason=missing_usage")
            raise ValueError("model usage is unavailable")
        usage = ModelUsage(
            input_tokens=reply.usage_metadata["input_tokens"],
            output_tokens=reply.usage_metadata["output_tokens"],
            estimated=False,
        )
        if not reply.tool_calls:
            content = reply.content.strip().lower() if isinstance(reply.content, str) else ""
            normalized = re.sub(r"[\s.!_-]+", " ", content).strip()
            explicit_no_findings = normalized in {
                "no findings",
                "no supported findings",
                "no findings found",
                "no supported findings found",
                "no findings identified",
                "no supported findings identified",
                "no issues found",
                "no bugs found",
                "no_findings",
            }
            if explicit_no_findings:
                return (
                    ModelResponse(
                        output=ReviewOutput(outcome="no_findings", findings=()),
                        usage=usage,
                    )
                    .model_dump_json()
                    .encode()
                )
            _LOGGER.warning("groq model invalid response reason=no_tool_calls")
            raise ValueError("invalid model response")
        final = [call for call in reply.tool_calls if call["name"] == "submit_review"]
        if final:
            if len(reply.tool_calls) != 1:
                _LOGGER.warning("groq model invalid response reason=mixed_final_tool_calls")
                raise ValueError("final output cannot be combined with tool calls")
            arguments = final[0].get("args")
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            if not isinstance(arguments, dict):
                _LOGGER.warning("groq model invalid response reason=non_dict_submit_review")
                raise ValueError("invalid submit_review arguments")
            try:
                output = ReviewOutput.model_validate_json(json.dumps(arguments))
            except ValueError:
                _LOGGER.warning("groq model invalid response reason=submit_review_validation")
                raise
            result = ModelResponse(output=output, usage=usage)
        else:
            calls_out = []
            for call in reply.tool_calls:
                if call["name"] != "request_context" or not call.get("id"):
                    _LOGGER.warning("groq model invalid response reason=unknown_tool_call")
                    raise ValueError("unknown or invalid model tool call")
                arguments = call.get("args")
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                if not isinstance(arguments, dict):
                    _LOGGER.warning("groq model invalid response reason=non_dict_request_context")
                    raise ValueError("invalid request_context arguments")
                arguments = {**arguments, "call_id": call["id"]}
                try:
                    calls_out.append(ToolRequest.model_validate_json(json.dumps(arguments)))
                except ValueError:
                    _LOGGER.warning("groq model invalid response reason=request_context_validation")
                    raise
            result = ModelResponse(tool_calls=tuple(calls_out), usage=usage)
        return result.model_dump_json().encode()
