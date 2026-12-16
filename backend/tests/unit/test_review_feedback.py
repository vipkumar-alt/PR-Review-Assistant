"""Feedback loop retains grounded candidates and exposes incomplete coverage."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.graph.contracts import CandidateFinding, EvidenceReference, ReviewOutput, SourceLocation
from app.integrations.model_provider import ModelProviderError
from app.services.budgets import BudgetExceeded
from app.services.finding_validation import RejectedCandidate, ValidatedCandidate, ValidationReport
from app.services.review_feedback import generate_validated_review


class Leases:
    @asynccontextmanager
    async def fenced_transaction(self, lease):
        class Session:
            async def get(self, model, review_id):
                return SimpleNamespace(
                    cancellation_requested=False,
                    deletion_requested=False,
                    draft_revision=0,
                    coverage={"initial_context": {"partial": False}},
                )

            async def scalars(self, statement):
                return []

            def add(self, value):
                pass

        yield Session()


class Dispatch:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.rounds = 0

    async def reserve_context_round(self):
        if not self.allowed:
            raise BudgetExceeded("context_rounds")
        self.rounds += 1


def finding(title):
    location = SourceLocation(
        repository_id=1, revision="a" * 40, path="src/a.py", side="RIGHT", start_line=1, end_line=1
    )
    return CandidateFinding(
        category="correctness",
        severity="high",
        title=title,
        explanation="Failure",
        failure_scenario="Fails in production",
        suggested_fix="Fix it",
        confidence="medium",
        confidence_rationale="Source",
        location=location,
        evidence=(EvidenceReference(source=location, content_sha256="b" * 64),),
    )


@pytest.mark.asyncio
async def test_feedback_retains_valid_and_reports_discarded(monkeypatch) -> None:
    good, bad, improved = finding("Good"), finding("Bad"), finding("Improved")
    outputs = iter(
        [
            ReviewOutput(outcome="findings", findings=(good, bad)),
            ReviewOutput(outcome="findings", findings=(improved,)),
        ]
    )
    feedback_seen = []

    async def generate(*args, validation_feedback=(), **kwargs):
        feedback_seen.append(validation_feedback)
        return next(outputs)

    async def validate(output, *args):
        if len(output.findings) == 2:
            return ValidationReport(
                (ValidatedCandidate("good", good),), (RejectedCandidate(1, "evidence"),)
            )
        return ValidationReport((ValidatedCandidate("improved", improved),), ())

    monkeypatch.setattr("app.services.review_feedback.generate_review", generate)
    monkeypatch.setattr("app.services.review_feedback.validate_candidates", validate)
    dispatch = Dispatch()
    result = await generate_validated_review(
        None, None, dispatch, Leases(), SimpleNamespace(review_id="r")
    )
    assert result.output.findings == (good, improved)
    assert result.partial and result.rejected_attempts == 1 and result.feedback_rounds == 1
    assert feedback_seen[1][0]["reason"] == "evidence" and dispatch.rounds == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["budget", "provider"])
async def test_failure_keeps_already_valid_findings(monkeypatch, failure) -> None:
    good, bad = finding("Good"), finding("Bad")
    calls = 0

    async def generate(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ModelProviderError("provider failed")
        return ReviewOutput(outcome="findings", findings=(good, bad))

    async def validate(output, *args):
        return ValidationReport(
            (ValidatedCandidate("good", good),), (RejectedCandidate(1, "location"),)
        )

    monkeypatch.setattr("app.services.review_feedback.generate_review", generate)
    monkeypatch.setattr("app.services.review_feedback.validate_candidates", validate)
    result = await generate_validated_review(
        None, None, Dispatch(allowed=failure != "budget"), Leases(), SimpleNamespace(review_id="r")
    )
    assert result.output.findings == (good,) and result.partial
    assert result.stop_reason == ("budget_exhausted" if failure == "budget" else "provider_error")
    assert result.budget_kind == ("context_rounds" if failure == "budget" else None)
