"""Model output and checkpoint state trust-boundary tests."""

from uuid import uuid4

import httpx
import pytest
from langgraph.graph import END, START, StateGraph
from pydantic import SecretStr, ValidationError

from app.graph.contracts import ReviewOutput, ReviewState, merge_references
from app.integrations.model_provider import ModelResponse, ModelUsage, ToolRequest


def test_checkpoint_state_rejects_clients_secrets_and_thread_mismatch() -> None:
    review_id = uuid4()
    state = ReviewState(review_id=review_id, thread_id=review_id)
    assert state.model_dump()["review_id"] == review_id
    with pytest.raises(ValidationError):
        ReviewState.model_validate(
            {"review_id": review_id, "thread_id": review_id, "client": httpx.AsyncClient()}
        )
    with pytest.raises(ValidationError):
        ReviewState.model_validate(
            {"review_id": review_id, "thread_id": review_id, "evidence_ids": (SecretStr("hidden"),)}
        )
    with pytest.raises(ValidationError):
        ReviewState(review_id=review_id, thread_id=uuid4())


def test_reducer_deduplicates_in_stable_order() -> None:
    first, second, third = uuid4(), uuid4(), uuid4()
    assert merge_references((first, second), (second, third)) == (first, second, third)


def test_reducer_runs_in_minimal_langgraph() -> None:
    review_id, first, second = uuid4(), uuid4(), uuid4()

    def collect(state: ReviewState) -> dict[str, tuple]:
        assert state.evidence_ids == (first,)
        return {"evidence_ids": (first, second)}

    builder = StateGraph(ReviewState)
    builder.add_node("collect", collect)
    builder.add_edge(START, "collect")
    builder.add_edge("collect", END)
    result = builder.compile().invoke(
        ReviewState(review_id=review_id, thread_id=review_id, evidence_ids=(first,))
    )
    assert result["evidence_ids"] == (first, second)


def test_structured_output_rejects_invented_shape_and_invalid_ranges() -> None:
    location = {
        "repository_id": 1,
        "revision": "a" * 40,
        "path": "src/a.py",
        "side": "RIGHT",
        "start_line": 3,
        "end_line": 2,
    }
    finding = {
        "category": "security",
        "severity": "high",
        "title": "Issue",
        "explanation": "Explanation",
        "failure_scenario": "A concrete failure",
        "suggested_fix": "Fix it",
        "confidence": "medium",
        "confidence_rationale": "Reason",
        "location": location,
        "evidence": [],
    }
    with pytest.raises(ValidationError):
        ReviewOutput.model_validate({"outcome": "findings", "findings": (finding,)})
    with pytest.raises(ValidationError):
        ReviewOutput(outcome="no_findings", findings=(finding,))
    with pytest.raises(ValidationError):
        ReviewOutput.model_validate({"outcome": "findings", "findings": ()})
    assert ReviewOutput(outcome="no_findings", findings=()).findings == ()


def test_tool_requests_cannot_name_arbitrary_urls_or_invalid_ranges() -> None:
    with pytest.raises(ValidationError):
        ToolRequest(
            call_id="1",
            name="read_file",
            side="RIGHT",
            path="https://evil.test/a",
            start_line=1,
            end_line=2,
        )
    with pytest.raises(ValidationError):
        ToolRequest(
            call_id="1", name="read_file", side="RIGHT", path="src/a.py", start_line=1, end_line=201
        )
    call = ToolRequest(
        call_id="1", name="read_file", side="RIGHT", path="src/a.py", start_line=1, end_line=200
    )
    usage = ModelUsage(input_tokens=2, output_tokens=3, estimated=False)
    assert ModelResponse(tool_calls=(call,), usage=usage).tool_calls == (call,)
    with pytest.raises(ValidationError):
        ModelResponse(tool_calls=(call, call), usage=usage)
    with pytest.raises(ValidationError):
        ModelResponse(usage=usage)
