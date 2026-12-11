"""Persist a validated initial review draft under the active job lease."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.events import append_event
from app.db.models import Finding, Review
from app.graph.contracts import ReviewOutput
from app.services.cancellation import CancellationRequested
from app.services.finding_validation import ValidationReport, validate_candidates
from app.services.job_leases import JobLease, JobLeaseService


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
) -> DraftResult:
    """Validate and persist in one fenced transaction; replay never replaces edits.

    This writes the draft only. Checkpointing an interrupt and transitioning to
    awaiting approval remain the responsibility of the workflow handler.
    """
    output = ReviewOutput.model_validate_json(output.model_dump_json())
    digest = hashlib.sha256(output.model_dump_json().encode()).hexdigest()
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
            select(Finding.id).where(Finding.review_id == review.id).limit(1)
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
