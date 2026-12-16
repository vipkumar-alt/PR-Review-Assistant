"""Optimistically revise one finding while preserving the complete draft."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Decision, Finding, Review
from app.graph.contracts import CandidateFinding, ReviewOutput
from app.services.finding_validation import finding_fingerprint, validate_candidates_in_session


class FindingChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str | None = Field(default=None, min_length=1, max_length=300)
    explanation: str | None = Field(default=None, min_length=1, max_length=4000)
    failure_scenario: str | None = Field(default=None, min_length=1, max_length=4000)
    suggested_fix: str | None = Field(default=None, min_length=1, max_length=4000)
    severity: Literal["high", "medium", "low"] | None = None

    @field_validator("title", "explanation", "failure_scenario", "suggested_fix")
    @classmethod
    def nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("edited text must not be blank")
        return value


class FindingEditConflict(ValueError):
    """The draft has changed or is not editable."""


class FindingNotFound(LookupError):
    """The review or requested finding does not exist."""


async def edit_finding(
    factory: async_sessionmaker[AsyncSession],
    *,
    review_id: UUID,
    finding_id: str,
    expected_revision: int,
    disposition: Literal["pending", "accepted", "dismissed", "edited"],
    changes: FindingChanges,
) -> int:
    edits = changes.model_dump(exclude_none=True)
    if edits and disposition != "edited":
        raise ValueError("text changes require edited disposition")
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None or review.deletion_requested:
            raise FindingNotFound
        if (
            review.status != "awaiting_approval"
            or review.cancellation_requested
            or review.draft_revision != expected_revision
        ):
            raise FindingEditConflict("draft is no longer editable or has changed")
        if await session.scalar(
            select(Decision.id).where(Decision.review_id == review_id).limit(1)
        ):
            raise FindingEditConflict("a decision has already been saved")
        rows = list(
            await session.scalars(
                select(Finding)
                .where(Finding.review_id == review_id, Finding.draft_revision == expected_revision)
                .order_by(Finding.stable_id)
            )
        )
        target = next((item for item in rows if item.stable_id == finding_id), None)
        if target is None:
            raise FindingNotFound
        current = CandidateFinding.model_validate_json(json.dumps({**target.current, **edits}))
        if disposition in {"accepted", "edited"}:
            try:
                report = await validate_candidates_in_session(
                    ReviewOutput(outcome="findings", findings=(current,)), session, review_id
                )
            except ValueError:
                raise FindingEditConflict("finding evidence cannot be verified") from None
            if report.rejected or len(report.accepted) != 1:
                raise FindingEditConflict("finding evidence cannot be verified")
            fingerprint = finding_fingerprint(current)
            for row in rows:
                if row.id != target.id and row.disposition != "dismissed":
                    other = CandidateFinding.model_validate_json(json.dumps(row.current))
                    if finding_fingerprint(other) == fingerprint:
                        raise FindingEditConflict("finding duplicates another draft finding")
        next_revision = expected_revision + 1
        for row in rows:
            new_current = current.model_dump(mode="json") if row.id == target.id else row.current
            session.add(
                Finding(
                    review_id=review_id,
                    stable_id=row.stable_id,
                    draft_revision=next_revision,
                    original=row.original,
                    current=new_current,
                    severity=current.severity if row.id == target.id else row.severity,
                    category=row.category,
                    location=row.location,
                    evidence=row.evidence,
                    disposition=disposition if row.id == target.id else row.disposition,
                )
            )
        review.draft_revision = next_revision
        await append_event(
            session,
            review_id=review_id,
            event_type="draft_updated",
            stage="awaiting_approval",
            payload={"draft_revision": next_revision},
        )
        return next_revision
