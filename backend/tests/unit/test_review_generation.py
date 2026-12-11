"""Review generation returns unverified structured candidates and bounds tool rounds."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.graph.contracts import CandidateFinding, EvidenceReference, ReviewOutput, SourceLocation
from app.integrations.fakes import ScriptedModelProvider
from app.integrations.model_provider import (
    ModelProviderError,
    ModelResponse,
    ModelUsage,
    ToolRequest,
)
from app.services.budgets import BudgetExceeded
from app.services.read_only_tools import ToolResult
from app.services.review_generation import ReviewGenerationError, generate_review


class Leases:
    def __init__(self, ranges):
        self.review = SimpleNamespace(
            cancellation_requested=False,
            coverage={"initial_context": {"ranges": ranges, "partial": False}},
        )

    @asynccontextmanager
    async def fenced_transaction(self, lease):
        class Session:
            async def get(inner, model, review_id):
                return self.review

        yield Session()


class Tools:
    async def execute(self, request):
        return ToolResult(
            request.call_id,
            request.name,
            {
                "status": "available",
                "path": "a.py",
                "repository_id": 1,
                "revision": "a" * 40,
                "content_sha256": "b" * 64,
                "blob_sha": "c" * 40,
                "lines": [{"number": 1, "text": "return bad"}],
            },
        )


class Dispatch:
    def __init__(self, rounds=1):
        self.remaining = rounds

    async def model(self, provider, request, *, input_token_allowance):
        assert input_token_allowance > 0
        return await provider.review(request)

    async def reserve_context_round(self):
        if not self.remaining:
            raise BudgetExceeded("context_rounds")
        self.remaining -= 1


def reference():
    return {
        "repository_id": 1,
        "revision": "a" * 40,
        "path": "a.py",
        "side": "RIGHT",
        "start_line": 1,
        "end_line": 1,
        "content_sha256": "b" * 64,
        "blob_sha": "c" * 40,
    }


@pytest.mark.asyncio
async def test_candidate_remains_an_unvalidated_proposal() -> None:
    location = SourceLocation(
        repository_id=1, revision="a" * 40, path="a.py", side="RIGHT", start_line=1, end_line=1
    )
    finding = CandidateFinding(
        category="correctness",
        severity="high",
        title="Failure",
        explanation="Incorrect result",
        failure_scenario="The result is wrong",
        suggested_fix="Fix it",
        confidence="medium",
        confidence_rationale="Code path",
        location=location,
        evidence=(EvidenceReference(source=location, content_sha256="b" * 64),),
    )
    usage = ModelUsage(input_tokens=1, output_tokens=1, estimated=False)
    model = ScriptedModelProvider(
        [ModelResponse(output=ReviewOutput(outcome="findings", findings=(finding,)), usage=usage)]
    )
    result = await generate_review(
        model,
        Tools(),
        Dispatch(),
        Leases([reference()]),
        SimpleNamespace(review_id="test"),
        output_tokens=20,
    )
    assert result.findings == (finding,)


@pytest.mark.asyncio
async def test_no_context_and_mismatched_evidence_fail_before_model() -> None:
    model = ScriptedModelProvider([])
    with pytest.raises(ReviewGenerationError, match="no eligible"):
        await generate_review(
            model, Tools(), Dispatch(), Leases([]), SimpleNamespace(review_id="test")
        )
    bad = {**reference(), "content_sha256": "f" * 64}
    with pytest.raises(ReviewGenerationError, match="inconsistent"):
        await generate_review(
            model, Tools(), Dispatch(), Leases([bad]), SimpleNamespace(review_id="test")
        )


@pytest.mark.asyncio
async def test_exhausted_round_prevents_requested_tool_execution() -> None:
    usage = ModelUsage(input_tokens=1, output_tokens=1, estimated=False)
    call = ToolRequest(call_id="x", name="list_tree", side="RIGHT")
    model = ScriptedModelProvider([ModelResponse(tool_calls=(call,), usage=usage)])
    with pytest.raises(BudgetExceeded, match="context_rounds"):
        await generate_review(
            model,
            Tools(),
            Dispatch(rounds=0),
            Leases([reference()]),
            SimpleNamespace(review_id="test"),
            output_tokens=20,
        )
    with pytest.raises(ModelProviderError, match="exhausted"):
        await generate_review(
            ScriptedModelProvider([]),
            Tools(),
            Dispatch(),
            Leases([reference()]),
            SimpleNamespace(review_id="test"),
            output_tokens=20,
        )
