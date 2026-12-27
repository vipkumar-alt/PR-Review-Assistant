"""Parallel specialist dispatch, aggregation, and critic checks for review candidates."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select

from app.db.models import Review, ReviewFile
from app.graph.contracts import (
    CandidateFinding,
    OrchestratorPlan,
    ReviewOutput,
)
from app.integrations.model_provider import (
    ModelFailureKind,
    ModelProvider,
    ModelProviderError,
)
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budgets import BudgetExceeded, BudgetKind
from app.services.cancellation import CancellationRequested
from app.services.finding_validation import finding_fingerprint
from app.services.job_leases import JobLease, JobLeaseService
from app.services.read_only_tools import ReadOnlyTools
from app.services.review_generation import ReviewGenerationError, generate_review

SpecialistRole = Literal["general", "security", "code_quality", "performance"]

_SPECIALIST_PROMPTS: dict[SpecialistRole, str] = {
    "general": (
        "You are the existing general code review specialist. Review only concrete correctness and "
        "business-logic defects: logical bugs, incorrect conditions, calculations, return values, "
        "missing edge cases, and functional regressions. "
        "Do not duplicate security, code-quality, or performance concerns. "
        "control-flow mistakes, and functional failures. Use the read-only tools and return only "
        "grounded candidates with a failure scenario and evidence."
    ),
    "security": (
        "You are the security review specialist. Review only concrete authorization, credential, "
        "injection, unsafe parsing, and sensitive-data risks. Use the read-only tools and avoid "
        "generic warnings that have no captured failure path."
    ),
    "code_quality": (
        "You are the code-quality review specialist. Report maintainability and readability "
        "defects with a concrete consequence: duplication, unnecessary complexity, poor naming, "
        "and bad practices. Do not report functional bugs unless they directly create or "
        "increase maintainability risk."
    ),
    "performance": (
        "You are the performance review specialist. Report concrete inefficient algorithms, "
        "unnecessary database or API calls, redundant work, memory inefficiency, or bottlenecks. "
        "Do not report security or ordinary maintainability concerns."
    ),
}


@dataclass(frozen=True, slots=True)
class SpecialistOutcome:
    role: SpecialistRole
    findings: tuple[CandidateFinding, ...] = ()
    provider_kind: ModelFailureKind | None = None
    budget_kind: BudgetKind | None = None
    failed: bool = False
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class MultiAgentCandidates:
    findings: tuple[CandidateFinding, ...]
    outcomes: tuple[SpecialistOutcome, ...]
    partial: bool
    plan: OrchestratorPlan
    critic_output: ReviewOutput | None = None


async def select_review_agents(
    leases: JobLeaseService,
    lease: JobLease,
) -> OrchestratorPlan:
    """Choose relevant specialists without replacing the existing general pass."""
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        files = list(
            await session.scalars(select(ReviewFile).where(ReviewFile.review_id == lease.review_id))
        )
    selected: list[SpecialistRole] = ["general"]
    reasons = {"general": "Preserve the existing general correctness and business-logic review."}
    patches = "\n".join(str(file.patch or "") for file in files).lower()
    context = dict((review.coverage or {}).get("initial_context") or {})
    range_count = len(context.get("ranges") or []) if isinstance(context.get("ranges"), list) else 0

    security_terms = (
        "auth",
        "password",
        "secret",
        "token",
        "sql",
        "execute(",
        "subprocess",
        "eval(",
        "pickle",
        "input(",
        "request.",
        "cookie",
        "jwt",
        "permission",
        "sanitize",
        "deserialize",
    )
    if any(term in patches for term in security_terms):
        selected.append("security")
        reasons["security"] = "The captured diff contains security-sensitive paths or operations."

    quality_terms = ("def ", "class ", "except ", "copy", "duplicate", "nested", "todo")
    if range_count >= 2 or any(term in patches for term in quality_terms):
        selected.append("code_quality")
        reasons["code_quality"] = (
            "The captured change has enough structure to assess maintainability."
        )

    performance_terms = (
        "for ",
        "while ",
        "select ",
        "query(",
        "request.",
        "fetch",
        "cache",
        "loop",
        "sleep",
        "list(",
        "open(",
        "join(",
        "append(",
        "bulk",
    )
    if any(term in patches for term in performance_terms):
        selected.append("performance")
        reasons["performance"] = "The captured diff contains candidate loops, queries, or I/O work."

    return OrchestratorPlan(selected=tuple(dict.fromkeys(selected)), reasons=reasons)


async def generate_specialist(
    role: SpecialistRole,
    provider: ModelProvider,
    tools: ReadOnlyTools,
    dispatch: BudgetedDispatch,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    validation_feedback: tuple[dict[str, object], ...],
    output_tokens: int,
    timeout_seconds: int,
) -> SpecialistOutcome:
    started = time.perf_counter()
    try:
        output = await generate_review(
            provider,
            tools,
            dispatch,
            leases,
            lease,
            output_tokens=output_tokens,
            timeout_seconds=timeout_seconds,
            validation_feedback=validation_feedback,
            system_prompt=_SPECIALIST_PROMPTS[role],
        )
    except BudgetExceeded as exc:
        return SpecialistOutcome(
            role=role,
            budget_kind=exc.kind,
            failed=True,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except ModelProviderError as exc:
        return SpecialistOutcome(
            role=role,
            provider_kind=exc.kind,
            failed=True,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except TimeoutError:
        return SpecialistOutcome(
            role=role,
            provider_kind="timeout",
            failed=True,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except ReviewGenerationError:
        return SpecialistOutcome(
            role=role,
            provider_kind="provider_error",
            failed=True,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except CancellationRequested:
        raise
    return SpecialistOutcome(
        role=role,
        findings=output.findings,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )


async def generate_multi_agent_candidates(
    provider: ModelProvider,
    tools: ReadOnlyTools,
    dispatch: BudgetedDispatch,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    validation_feedback: tuple[dict[str, object], ...] = (),
    output_tokens: int = 8192,
    timeout_seconds: int = 60,
) -> MultiAgentCandidates:
    plan = await select_review_agents(leases, lease)
    outcomes = await asyncio.gather(
        *(
            generate_specialist(
                role,
                provider,
                tools,
                dispatch,
                leases,
                lease,
                validation_feedback=validation_feedback,
                output_tokens=output_tokens,
                timeout_seconds=timeout_seconds,
            )
            for role in plan.selected
        )
    )
    aggregated = aggregate_specialist_findings(outcomes)
    critic_prompt = (
        "You are the critic and verification agent. Evaluate only the proposed findings supplied "
        "as previous validation feedback. Reject false positives, unsupported claims, invalid "
        "locations, weak evidence, and incorrect categories or severity. Preserve only findings "
        "that remain concrete and evidence-backed. Do not invent evidence or locations."
    )
    critic_output: ReviewOutput | None = None
    critic_failed = False
    if aggregated:
        proposed = tuple(
            {
                "candidate_index": index,
                "finding": finding.model_dump(mode="json"),
            }
            for index, finding in enumerate(aggregated)
        )
        try:
            critic_output = await generate_review(
                provider,
                tools,
                dispatch,
                leases,
                lease,
                output_tokens=output_tokens,
                timeout_seconds=timeout_seconds,
                validation_feedback=proposed,
                system_prompt=critic_prompt,
            )
        except (BudgetExceeded, ModelProviderError, TimeoutError, ReviewGenerationError):
            critic_failed = True
    else:
        critic_output = ReviewOutput(outcome="no_findings", findings=())
    verified = tuple(critic_output.findings) if critic_output is not None else tuple(aggregated)
    findings = critique_specialist_findings(verified)
    partial = any(outcome.failed for outcome in outcomes)
    if critic_failed:
        partial = True
    return MultiAgentCandidates(
        findings=tuple(findings),
        outcomes=tuple(outcomes),
        partial=partial,
        plan=plan,
        critic_output=critic_output,
    )


def aggregate_specialist_findings(
    outcomes: tuple[SpecialistOutcome, ...] | list[SpecialistOutcome],
) -> tuple[CandidateFinding, ...]:
    def normalized(value: str) -> set[str]:
        return {
            token
            for token in "".join(
                character.lower() if character.isalnum() else " " for character in value
            ).split()
            if len(token) >= 4
        }

    def same_issue(left: CandidateFinding, right: CandidateFinding) -> bool:
        if (
            left.category != right.category
            or left.location.path != right.location.path
            or left.location.side != right.location.side
            or left.location.start_line != right.location.start_line
            or left.location.end_line != right.location.end_line
        ):
            return False
        title_left = normalized(left.title)
        title_right = normalized(right.title)
        title_overlap = (
            len(title_left & title_right) / max(1, min(len(title_left), len(title_right)))
            if title_left and title_right
            else 0
        )
        scenario_left = normalized(left.failure_scenario)
        scenario_right = normalized(right.failure_scenario)
        scenario_overlap = (
            len(scenario_left & scenario_right)
            / max(1, min(len(scenario_left), len(scenario_right)))
            if scenario_left and scenario_right
            else 0
        )
        return title_overlap >= 0.6 or scenario_overlap >= 0.6

    accepted: dict[str, CandidateFinding] = {}
    for outcome in outcomes:
        for finding in outcome.findings:
            stable_id = finding_fingerprint(finding)
            existing_key = next(
                (key for key, existing in accepted.items() if same_issue(existing, finding)),
                None,
            )
            if existing_key is None:
                accepted[stable_id] = finding
                continue
            previous = accepted[existing_key]
            evidence_count = max(len(previous.evidence), len(finding.evidence))
            if len(finding.evidence) > len(previous.evidence):
                accepted[existing_key] = finding
            elif evidence_count == len(finding.evidence) and finding.confidence == "high":
                accepted[existing_key] = finding
    return tuple(accepted.values())


def critique_specialist_findings(
    findings: tuple[CandidateFinding, ...],
) -> tuple[CandidateFinding, ...]:
    """Deterministic critic: reject role/category contradictions and unsupported text."""
    allowed_categories = {
        "general": {"correctness", "maintainability"},
        "security": {"security"},
        "code_quality": {"maintainability", "correctness"},
        "performance": {"performance", "maintainability"},
    }
    verified: list[CandidateFinding] = []
    seen: set[str] = set()
    for finding in findings:
        fingerprint = finding_fingerprint(finding)
        if finding.title.strip() == "" or finding.confidence_rationale.strip() == "":
            continue
        matching_role = next(
            (
                role
                for role, categories in allowed_categories.items()
                if finding.category in categories
            ),
            None,
        )
        if matching_role is None or fingerprint in seen:
            continue
        seen.add(fingerprint)
        verified.append(finding)
    return tuple(verified)
