"""Bounded evidence-feedback loop that retains independently grounded findings."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Literal

from sqlalchemy import select

from app.db.events import append_event
from app.db.models import Finding, Review
from app.graph.contracts import CandidateFinding, ReviewOutput
from app.integrations.model_provider import ModelFailureKind, ModelProvider, ModelProviderError
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budgets import BudgetExceeded, BudgetKind
from app.services.cancellation import CancellationRequested
from app.services.finding_validation import validate_candidates
from app.services.job_leases import JobLease, JobLeaseService
from app.services.read_only_tools import ReadOnlyTools
from app.services.review_generation import ReviewGenerationError, generate_review


@dataclass(frozen=True, slots=True)
class FeedbackReview:
    """Transient result; final draft storage must revalidate under its own fence."""

    output: ReviewOutput = field(repr=False)
    partial: bool
    stop_reason: Literal["complete", "feedback_limit", "budget_exhausted", "provider_error"]
    rejected_attempts: int
    feedback_rounds: int
    budget_kind: BudgetKind | None = None
    provider_kind: ModelFailureKind | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.output, ReviewOutput)
            or type(self.partial) is not bool
            or self.stop_reason
            not in {"complete", "feedback_limit", "budget_exhausted", "provider_error"}
            or type(self.rejected_attempts) is not int
            or self.rejected_attempts < 0
            or type(self.feedback_rounds) is not int
            or self.feedback_rounds < 0
        ):
            raise ValueError("invalid review feedback coverage")


async def generate_validated_review(
    provider: ModelProvider,
    tools: ReadOnlyTools,
    dispatch: BudgetedDispatch,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    max_feedback_rounds: int = 2,
    output_tokens: int = 8192,
    timeout_seconds: int = 60,
) -> FeedbackReview:
    """Retry unsupported candidates within explicit budgets; keep grounded findings.

    Messages and candidate text stay in memory. Failed/uncertain calls are
    accounted for by the dispatcher. Cancellation and lease loss propagate.
    """
    if type(max_feedback_rounds) is not int or not 0 <= max_feedback_rounds <= 5:
        raise ValueError("invalid feedback round limit")
    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        context = (review.coverage or {}).get("initial_context")
        if not isinstance(context, dict) or type(context.get("partial")) is not bool:
            raise ReviewGenerationError("initial review context is unavailable")
        initial_partial = context["partial"]
        saved = list(
            await session.scalars(
                select(Finding)
                .where(Finding.review_id == lease.review_id, Finding.draft_revision == 0)
                .order_by(Finding.id)
            )
        )
        if len(saved) > 100:
            raise ReviewGenerationError("too many provisional findings")
        accepted: dict[str, CandidateFinding] = {
            row.stable_id: CandidateFinding.model_validate_json(json.dumps(row.original))
            for row in saved
        }
    feedback: tuple[dict[str, object], ...] = ()
    rejected_attempts = 0
    rounds = 0
    ever_unresolved = False

    def finish(
        reason: Literal["complete", "feedback_limit", "budget_exhausted", "provider_error"],
        *,
        unresolved: bool,
    ) -> FeedbackReview:
        findings = tuple(accepted.values())
        output = ReviewOutput(outcome="findings" if findings else "no_findings", findings=findings)
        return FeedbackReview(
            output,
            bool(initial_partial or unresolved or ever_unresolved),
            reason,
            rejected_attempts,
            rounds,
        )

    while True:
        try:
            output = await generate_review(
                provider,
                tools,
                dispatch,
                leases,
                lease,
                output_tokens=output_tokens,
                timeout_seconds=timeout_seconds,
                validation_feedback=feedback,
            )
        except BudgetExceeded as exc:
            return replace(finish("budget_exhausted", unresolved=True), budget_kind=exc.kind)
        except ModelProviderError as exc:
            return replace(finish("provider_error", unresolved=True), provider_kind=exc.kind)
        except TimeoutError:
            return replace(finish("provider_error", unresolved=True), provider_kind="timeout")
        report = await validate_candidates(output, leases, lease)
        capped = False
        async with leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            if review is None or review.cancellation_requested or review.deletion_requested:
                raise CancellationRequested("review cancellation requested")
            if review.draft_revision != 0:
                raise ReviewGenerationError("draft already exists")
            for item in report.accepted:
                if item.stable_id not in accepted:
                    if len(accepted) >= 100:
                        capped = True
                        continue
                    data = item.finding.model_dump(mode="json")
                    session.add(
                        Finding(
                            review_id=lease.review_id,
                            stable_id=item.stable_id,
                            draft_revision=0,
                            original=data,
                            current=dict(data),
                            severity=item.finding.severity,
                            category=item.finding.category,
                            location=item.finding.location.model_dump(mode="json"),
                            evidence=[
                                entry.model_dump(mode="json") for entry in item.finding.evidence
                            ],
                            disposition="pending",
                        )
                    )
                    accepted[item.stable_id] = item.finding
        rejected_attempts += len(report.rejected)
        if capped:
            return finish("feedback_limit", unresolved=True)
        unresolved = [item for item in report.rejected if item.reason != "duplicate"]
        if unresolved:
            ever_unresolved = True
        if not unresolved:
            return finish("complete", unresolved=bool(feedback and not output.findings))
        if rounds >= max_feedback_rounds:
            return finish("feedback_limit", unresolved=True)
        feedback = tuple(
            {
                "candidate_index": item.index,
                "reason": item.reason,
                "location": output.findings[item.index].location.model_dump(mode="json"),
            }
            for item in unresolved
        )
        try:
            await dispatch.reserve_context_round()
        except BudgetExceeded as exc:
            return replace(finish("budget_exhausted", unresolved=True), budget_kind=exc.kind)
        rounds += 1


async def generate_multi_agent_validated_review(
    provider: ModelProvider,
    tools: ReadOnlyTools,
    dispatch: BudgetedDispatch,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    max_feedback_rounds: int = 2,
    output_tokens: int = 8192,
    timeout_seconds: int = 60,
) -> FeedbackReview:
    """Run parallel specialists, aggregate candidates, verify, and retain grounded findings."""
    if type(max_feedback_rounds) is not int or not 0 <= max_feedback_rounds <= 5:
        raise ValueError("invalid feedback round limit")
    from app.services.multi_agent_review import generate_multi_agent_candidates

    async with leases.fenced_transaction(lease) as session:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        context = (review.coverage or {}).get("initial_context")
        if not isinstance(context, dict) or type(context.get("partial")) is not bool:
            raise ReviewGenerationError("initial review context is unavailable")
        initial_partial = context["partial"]
        saved = list(
            await session.scalars(
                select(Finding)
                .where(Finding.review_id == lease.review_id, Finding.draft_revision == 0)
                .order_by(Finding.id)
            )
        )
        if len(saved) > 100:
            raise ReviewGenerationError("too many provisional findings")
        accepted: dict[str, CandidateFinding] = {
            row.stable_id: CandidateFinding.model_validate_json(json.dumps(row.original))
            for row in saved
        }

    feedback: tuple[dict[str, object], ...] = ()
    rejected_attempts = 0
    rounds = 0
    ever_unresolved = False

    def finish(
        reason: Literal["complete", "feedback_limit", "budget_exhausted", "provider_error"],
        *,
        unresolved: bool,
        outcomes: tuple[object, ...] = (),
    ) -> FeedbackReview:
        findings = tuple(accepted.values())
        output = ReviewOutput(outcome="findings" if findings else "no_findings", findings=findings)
        partial = bool(
            initial_partial
            or unresolved
            or ever_unresolved
            or any(getattr(outcome, "failed", False) for outcome in outcomes)
        )
        return FeedbackReview(output, partial, reason, rejected_attempts, rounds)

    while True:
        try:
            result = await generate_multi_agent_candidates(
                provider,
                tools,
                dispatch,
                leases,
                lease,
                validation_feedback=feedback,
                output_tokens=output_tokens,
                timeout_seconds=timeout_seconds,
            )
        except BudgetExceeded as exc:
            return replace(
                finish("budget_exhausted", unresolved=True),
                budget_kind=exc.kind,
            )
        except ModelProviderError as exc:
            return replace(
                finish("provider_error", unresolved=True),
                provider_kind=exc.kind,
            )
        except TimeoutError:
            return replace(
                finish("provider_error", unresolved=True),
                provider_kind="timeout",
            )
        async with leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            if review is None or review.cancellation_requested or review.deletion_requested:
                raise CancellationRequested("review cancellation requested")
            coverage = dict(review.coverage or {})
            round_marker = f"{rounds}:{len(feedback)}"
            previous = coverage.get("multi_agent")
            if not isinstance(previous, dict):
                previous = {}
            prior_rounds = previous.get("rounds")
            if not isinstance(prior_rounds, list):
                prior_rounds = []
            if round_marker not in prior_rounds:
                agent_statuses = [
                    {
                        "role": outcome.role,
                        "status": "failed" if outcome.failed else "completed",
                        "duration_ms": outcome.duration_ms,
                        "findings": len(outcome.findings),
                        "error_kind": outcome.provider_kind or outcome.budget_kind,
                    }
                    for outcome in result.outcomes
                ]
                coverage["multi_agent"] = {
                    "orchestrator": {
                        "selected": list(result.plan.selected),
                        "reasons": result.plan.reasons,
                    },
                    "agents": agent_statuses,
                    "rounds": [*prior_rounds, round_marker],
                    "aggregated_findings": len(result.findings),
                    "critic": {
                        "status": ("completed" if result.critic_output is not None else "failed"),
                        "findings": len(result.critic_output.findings)
                        if result.critic_output is not None
                        else 0,
                    },
                }
                review.coverage = coverage
                for status in agent_statuses:
                    await append_event(
                        session,
                        review_id=lease.review_id,
                        event_type=(
                            "agent_failed" if status["status"] == "failed" else "agent_completed"
                        ),
                        stage="running",
                        payload={
                            "role": status["role"],
                            "duration_ms": status["duration_ms"],
                            "findings": status["findings"],
                            "error_kind": status["error_kind"],
                        },
                    )
                await append_event(
                    session,
                    review_id=lease.review_id,
                    event_type="agent_aggregated",
                    stage="running",
                    payload={"findings": len(result.findings)},
                )
                await append_event(
                    session,
                    review_id=lease.review_id,
                    event_type="agent_critic",
                    stage="running",
                    payload={
                        "status": coverage["multi_agent"]["critic"]["status"],
                        "findings": coverage["multi_agent"]["critic"]["findings"],
                    },
                )
        if (
            not result.findings
            and len(result.outcomes) >= 1
            and all(outcome.failed for outcome in result.outcomes)
        ):
            budget_kind = next(
                (
                    outcome.budget_kind
                    for outcome in result.outcomes
                    if outcome.budget_kind is not None
                ),
                None,
            )
            if budget_kind is not None:
                return replace(
                    finish("budget_exhausted", unresolved=True, outcomes=result.outcomes),
                    budget_kind=budget_kind,
                )
            provider_kind: ModelFailureKind = next(
                (
                    outcome.provider_kind
                    for outcome in result.outcomes
                    if outcome.provider_kind is not None
                ),
                "provider_error",
            )
            return replace(
                finish("provider_error", unresolved=True, outcomes=result.outcomes),
                provider_kind=provider_kind,
            )
        output = ReviewOutput(
            outcome="findings" if result.findings else "no_findings",
            findings=result.findings,
        )
        report = await validate_candidates(output, leases, lease)
        async with leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            if review is None or review.cancellation_requested or review.deletion_requested:
                raise CancellationRequested("review cancellation requested")
            if review.draft_revision != 0:
                raise ReviewGenerationError("draft already exists")
            for item in report.accepted:
                if item.stable_id not in accepted:
                    if len(accepted) >= 100:
                        return finish("feedback_limit", unresolved=True, outcomes=result.outcomes)
                    data = item.finding.model_dump(mode="json")
                    session.add(
                        Finding(
                            review_id=lease.review_id,
                            stable_id=item.stable_id,
                            draft_revision=0,
                            original=data,
                            current=dict(data),
                            severity=item.finding.severity,
                            category=item.finding.category,
                            location=item.finding.location.model_dump(mode="json"),
                            evidence=[
                                entry.model_dump(mode="json") for entry in item.finding.evidence
                            ],
                            disposition="pending",
                        )
                    )
                    accepted[item.stable_id] = item.finding
        rejected_attempts += len(report.rejected)
        unresolved = [item for item in report.rejected if item.reason != "duplicate"]
        if unresolved:
            ever_unresolved = True
        if not unresolved:
            return finish(
                "complete",
                unresolved=result.partial,
                outcomes=result.outcomes,
            )
        if rounds >= max_feedback_rounds:
            return finish("feedback_limit", unresolved=True, outcomes=result.outcomes)
        feedback = tuple(
            {
                "candidate_index": item.index,
                "reason": item.reason,
                "location": output.findings[item.index].location.model_dump(mode="json"),
            }
            for item in unresolved
        )
        try:
            await dispatch.reserve_context_round()
        except BudgetExceeded as exc:
            return replace(
                finish("budget_exhausted", unresolved=True, outcomes=result.outcomes),
                budget_kind=exc.kind,
            )
        rounds += 1
