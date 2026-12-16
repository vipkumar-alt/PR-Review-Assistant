"""Sanitized terminal job outcomes committed with the current lease."""

from __future__ import annotations

from typing import Literal, get_args

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Job, Review
from app.integrations.model_provider import ModelFailureKind
from app.services.budgets import BudgetKind
from app.services.cancellation import CancellationRequested
from app.services.job_leases import JobLease, LeaseLostError

FailureCode = Literal[
    "unsupported_scope",
    "no_context",
    "github_error",
    "github_rate_limited",
    "github_permission",
    "github_not_found",
    "github_transient",
    "invalid_snapshot",
    "invalid_files",
    "review_error",
    "budget_exhausted",
    "timeout",
    "unexpected_error",
    "model_error",
]


class TerminalJobFailure(Exception):
    """A known terminal outcome carrying an allowlisted, non-sensitive code."""

    def __init__(
        self,
        code: FailureCode,
        *,
        budget_kind: BudgetKind | None = None,
        provider_kind: ModelFailureKind | None = None,
    ) -> None:
        if code not in {
            "unsupported_scope",
            "no_context",
            "github_error",
            "github_rate_limited",
            "github_permission",
            "github_not_found",
            "github_transient",
            "invalid_snapshot",
            "invalid_files",
            "review_error",
            "budget_exhausted",
            "timeout",
            "unexpected_error",
            "model_error",
        }:
            raise ValueError("invalid terminal failure code")
        if budget_kind is not None and (
            code != "budget_exhausted" or budget_kind not in get_args(BudgetKind)
        ):
            raise ValueError("invalid budget failure detail")
        if provider_kind is not None and (
            code != "model_error" or provider_kind not in get_args(ModelFailureKind)
        ):
            raise ValueError("invalid model failure detail")
        self.code = code
        self.budget_kind = budget_kind
        self.provider_kind = provider_kind
        super().__init__(code)


async def finalize_failure(
    factory: async_sessionmaker[AsyncSession], lease: JobLease, failure: TerminalJobFailure
) -> None:
    """Commit review, event, and job status atomically; cancellation wins races."""
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == lease.review_id).with_for_update()
        )
        if review is None or review.deletion_requested:
            raise LeaseLostError("review no longer exists")
        if review.cancellation_requested:
            raise CancellationRequested("review cancellation requested")
        job_id = await session.scalar(
            update(Job)
            .where(
                Job.id == lease.job_id,
                Job.review_id == lease.review_id,
                Job.status == "running",
                Job.lease_owner == lease.owner,
                Job.attempts == lease.attempt,
                Job.lease_expires_at > func.clock_timestamp(),
            )
            .values(status="failed", error=failure.code, lease_owner=None, lease_expires_at=None)
            .returning(Job.id)
        )
        if job_id is None:
            raise LeaseLostError("job lease has expired or changed owner")
        status = "unsupported" if failure.code == "unsupported_scope" else "failed"
        review.status = status
        review.error = failure.code
        if failure.budget_kind is not None:
            usage = dict(review.usage or {})
            usage["failure_budget_kind"] = failure.budget_kind
            review.usage = usage
        if failure.provider_kind is not None:
            usage = dict(review.usage or {})
            usage["failure_provider_kind"] = failure.provider_kind
            review.usage = usage
        payload = {"status": status, "reason": failure.code}
        if failure.budget_kind is not None:
            payload["budget_kind"] = failure.budget_kind
        if failure.provider_kind is not None:
            payload["provider_kind"] = failure.provider_kind
        await append_event(
            session,
            review_id=review.id,
            event_type="status_changed",
            stage=status,
            payload=payload,
        )
