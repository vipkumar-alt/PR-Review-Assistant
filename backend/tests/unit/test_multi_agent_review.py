from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.graph.contracts import (
    CandidateFinding,
    EvidenceReference,
    OrchestratorPlan,
    ReviewOutput,
    SourceLocation,
)
from app.integrations.model_provider import ModelProviderError
from app.services.multi_agent_review import (
    SpecialistOutcome,
    aggregate_specialist_findings,
    critique_specialist_findings,
)


def finding(title: str, category: str = "correctness") -> CandidateFinding:
    location = SourceLocation(
        repository_id=1,
        revision="a" * 40,
        path="src/a.py",
        side="RIGHT",
        start_line=1,
        end_line=1,
    )
    return CandidateFinding(
        category=category,
        severity="high",
        title=title,
        explanation="Concrete failure",
        failure_scenario="The request fails",
        suggested_fix="Validate the input",
        confidence="high",
        confidence_rationale="The source is directly retrieved",
        location=location,
        evidence=(EvidenceReference(source=location, content_sha256="b" * 64),),
    )


def test_aggregator_deduplicates_and_preserves_strongest_evidence() -> None:
    duplicate = finding("The same issue")
    stronger_location = duplicate.location
    stronger = CandidateFinding.model_validate(
        {
            **duplicate.model_dump(),
            "evidence": (
                {
                    "source": stronger_location.model_dump(),
                    "content_sha256": "b" * 64,
                },
                {
                    "source": {
                        **stronger_location.model_dump(),
                        "start_line": 1,
                        "end_line": 1,
                    },
                    "content_sha256": "c" * 64,
                },
            ),
        }
    )
    outcomes = (
        SpecialistOutcome(role="general", findings=(duplicate,)),
        SpecialistOutcome(role="code_quality", findings=(stronger,)),
    )
    result = aggregate_specialist_findings(outcomes)
    assert len(result) == 1
    assert len(result[0].evidence) == 2


def test_critic_rejects_duplicate() -> None:
    valid = finding("Valid")
    result = critique_specialist_findings((valid, valid))
    assert result == (valid,)


def test_aggregator_keeps_distinct_issues_at_the_same_location() -> None:
    first = finding("Null pointer")
    second = CandidateFinding.model_validate(
        {
            **finding("Slow loop").model_dump(),
            "category": "performance",
        }
    )
    result = aggregate_specialist_findings(
        (
            SpecialistOutcome(role="general", findings=(first,)),
            SpecialistOutcome(role="performance", findings=(second,)),
        )
    )
    assert len(result) == 2


@pytest.mark.asyncio
async def test_specialists_dispatch_in_parallel(monkeypatch) -> None:
    from app.services import multi_agent_review

    seen: list[str] = []
    plan = OrchestratorPlan(
        selected=("general", "security", "code_quality", "performance"),
        reasons={"general": "Preserve general review."},
    )

    async def fake_generate(*args, system_prompt=None, **kwargs):
        seen.append(system_prompt or "")
        return ReviewOutput(outcome="no_findings", findings=())

    monkeypatch.setattr(multi_agent_review, "generate_review", fake_generate)

    async def fake_plan(*args, **kwargs):
        return plan

    monkeypatch.setattr(multi_agent_review, "select_review_agents", fake_plan)
    result = await multi_agent_review.generate_multi_agent_candidates(
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
    )
    assert len(seen) == 4
    assert any("general" in prompt for prompt in seen)
    assert any("security" in prompt for prompt in seen)
    assert any("code-quality" in prompt for prompt in seen)
    assert any("performance" in prompt for prompt in seen)
    assert result.partial is False


@pytest.mark.asyncio
async def test_specialist_failure_isolated_as_partial_coverage(monkeypatch) -> None:
    from app.services import multi_agent_review

    calls = 0
    plan = OrchestratorPlan(
        selected=("general", "security", "code_quality", "performance"),
        reasons={"general": "Preserve general review."},
    )

    async def fake_generate(*args, system_prompt=None, **kwargs):
        nonlocal calls
        calls += 1
        if (system_prompt or "").startswith("You are the security"):
            raise ModelProviderError("provider unavailable", kind="provider_unavailable")
        return ReviewOutput(outcome="no_findings", findings=())

    monkeypatch.setattr(multi_agent_review, "generate_review", fake_generate)

    async def fake_plan(*args, **kwargs):
        return plan

    monkeypatch.setattr(multi_agent_review, "select_review_agents", fake_plan)
    result = await multi_agent_review.generate_multi_agent_candidates(
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
    )
    assert calls == 4
    assert result.partial is True
    assert sum(outcome.failed for outcome in result.outcomes) == 1


@pytest.mark.asyncio
async def test_orchestrator_selects_general_and_relevant_specialists() -> None:
    from app.services.multi_agent_review import select_review_agents

    class Session:
        async def get(self, model, review_id):
            return SimpleNamespace(
                cancellation_requested=False,
                coverage={"initial_context": {"ranges": [{"path": "a.py"}, {"path": "b.py"}]}},
            )

        async def scalars(self, statement):
            return [
                SimpleNamespace(
                    patch="for item in values:\\n  db.query(item.id)\\n  password = request.data"
                )
            ]

    class Leases:
        @asynccontextmanager
        async def fenced_transaction(self, lease):
            yield Session()

    plan = await select_review_agents(Leases(), SimpleNamespace(review_id="r"))
    assert plan.selected == ("general", "security", "code_quality", "performance")
