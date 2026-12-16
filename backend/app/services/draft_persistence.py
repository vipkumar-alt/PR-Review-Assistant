"""Persist a validated initial review draft under the active job lease."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.events import append_event
from app.db.models import Finding, Review
from app.graph.contracts import ReviewOutput
from app.services.cancellation import CancellationRequested
from app.services.finding_validation import ValidationReport, validate_candidates
from app.services.job_leases import JobLease, JobLeaseService
from app.services.review_feedback import FeedbackReview


class DraftConflict(ValueError):
    """A draft replay or write conflicts with the already persisted generation."""


@dataclass(frozen=True, slots=True)
class DraftResult:
    revision: int
    accepted_count: int
    rejected_count: int


async def persist_initial_draft(
    output: ReviewOutput,
    leases: JobLeaseService,
    lease: JobLease,
    *,
    generation_id: UUID,
    feedback: FeedbackReview | None = None,
) -> DraftResult:
    """Validate and persist in one fenced transaction; replay never replaces edits.

    This writes the draft only. Checkpointing an interrupt and transitioning to
    awaiting approval remain the responsibility of the workflow handler.
    """
    output = ReviewOutput.model_validate_json(output.model_dump_json())
    if feedback is not None and feedback.output != output:
        raise ValueError("feedback output does not match draft")
    feedback_data: dict[str, object] | None = (
        None
        if feedback is None
        else {
            "partial": feedback.partial,
            "stop_reason": feedback.stop_reason,
            "rejected_attempts": feedback.rejected_attempts,
            "feedback_rounds": feedback.feedback_rounds,
        }
    )
    if feedback is not None and feedback.budget_kind is not None and feedback_data is not None:
        feedback_data["budget_kind"] = feedback.budget_kind
    if feedback is not None and feedback.provider_kind is not None and feedback_data is not None:
        feedback_data["provider_kind"] = feedback.provider_kind
    digest_input = (
        output.model_dump_json()
        if feedback_data is None
        else json.dumps(
            {"output": output.model_dump(mode="json"), "feedback": feedback_data},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
    )
    digest = hashlib.sha256(digest_input.encode()).hexdigest()
    stored: list[DraftResult] = []

    async def store(session: AsyncSession, report: ValidationReport) -> None:
        review = await session.get(Review, lease.review_id)
        if review is None or review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        coverage = dict(review.coverage or {})
        marker = coverage.get("draft_generation")
        if marker is not None:
            if (
                not isinstance(marker, dict)
                or marker.get("id") != str(generation_id)
                or marker.get("output_hash") != digest
                or type(marker.get("revision")) is not int
                or type(marker.get("accepted_count")) is not int
                or type(marker.get("rejected_count")) is not int
            ):
                raise DraftConflict("draft generation conflicts with persisted draft")
            stored.append(
                DraftResult(marker["revision"], marker["accepted_count"], marker["rejected_count"])
            )
            return
        if review.status != "running" or review.draft_revision != 0:
            raise DraftConflict("review cannot accept an initial draft")
        existing = await session.scalar(
            select(Finding.id)
            .where(Finding.review_id == review.id, Finding.draft_revision != 0)
            .limit(1)
        )
        if existing is not None:
            raise DraftConflict("unexpected findings already exist")
        revision = 1
        for accepted in report.accepted:
            data = accepted.finding.model_dump(mode="json")
            session.add(
                Finding(
                    review_id=review.id,
                    stable_id=accepted.stable_id,
                    draft_revision=revision,
                    original=data,
                    current=dict(data),
                    severity=accepted.finding.severity,
                    category=accepted.finding.category,
                    location=accepted.finding.location.model_dump(mode="json"),
                    evidence=[item.model_dump(mode="json") for item in accepted.finding.evidence],
                    disposition="pending",
                )
            )
        review.draft_revision = revision
        await session.execute(
            delete(Finding).where(Finding.review_id == review.id, Finding.draft_revision == 0)
        )
        if feedback_data is not None:
            coverage["validation_feedback"] = feedback_data
        coverage["draft_generation"] = {
            "id": str(generation_id),
            "output_hash": digest,
            "revision": revision,
            "accepted_count": len(report.accepted),
            "rejected_count": len(report.rejected),
        }
        review.coverage = coverage
        await append_event(
            session,
            review_id=review.id,
            event_type="draft_prepared",
            stage="running",
            payload={
                "draft_revision": revision,
                "findings": len(report.accepted),
                "rejected": len(report.rejected),
            },
        )
        stored.append(DraftResult(revision, len(report.accepted), len(report.rejected)))

    await validate_candidates(output, leases, lease, after_validation=store)
    return stored[0]
