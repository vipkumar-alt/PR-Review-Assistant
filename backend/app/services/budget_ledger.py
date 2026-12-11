"""Lease-fenced persistence for model and tool budget reservations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any, TypeVar, cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, Review
from app.services.budget_clock import accrue_clock, clock_owned
from app.services.budgets import (
    BudgetLimits,
    BudgetUsage,
    ModelReservation,
    account_active_time,
    reserve_context_round,
    reserve_model_attempt,
    reserve_tool_attempt,
    settle_model_attempt,
)
from app.services.cancellation import CancellationRequested
from app.services.job_leases import JobLease, JobLeaseService

T = TypeVar("T")


async def _database_now(session: AsyncSession) -> datetime:
    now = await session.scalar(select(func.clock_timestamp()))
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("database clock is unavailable")
    return now


def _load(value: Any) -> BudgetUsage:
    if value is None:
        return BudgetUsage()
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "tool_calls",
            "model_calls",
            "context_rounds",
            "committed_tokens",
            "reservations",
            "active_milliseconds",
        }
        or not isinstance(value["reservations"], list)
    ):
        raise ValueError("invalid persisted budget")
    try:
        reservations = tuple(
            ModelReservation(UUID(item["id"]), item["input_tokens"], item["output_tokens"])
            for item in value["reservations"]
        )
        return BudgetUsage(
            tool_calls=value["tool_calls"],
            model_calls=value["model_calls"],
            context_rounds=value["context_rounds"],
            committed_tokens=value["committed_tokens"],
            reservations=reservations,
            active_milliseconds=value["active_milliseconds"],
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("invalid persisted budget") from None


def _dump(usage: BudgetUsage) -> dict[str, Any]:
    result = asdict(usage)
    for item in result["reservations"]:
        item["id"] = str(item["id"])
    return result


class BudgetLedger:
    """Reserve a budget in the same database lock used to fence job writes.

    Reservations are committed before dispatch. Ambiguous model calls retain
    their reserved allowance, including after another worker takes the lease.
    """

    def __init__(self, limits: BudgetLimits, leases: JobLeaseService, lease: JobLease) -> None:
        self._limits, self._leases, self._lease = limits, leases, lease

    async def _change(
        self,
        operation: Callable[[BudgetUsage], tuple[BudgetUsage, T]],
        *,
        initial_context: bool = False,
    ) -> T:
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is None or review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if review.usage is not None and not isinstance(review.usage, dict):
                raise ValueError("invalid review usage")
            record = dict(review.usage or {})
            usage = _load(record.get("budget"))
            if (clock := record.get("active_clock")) is not None:
                if not clock_owned(clock, self._lease):
                    raise ValueError("active clock requires recovery")
                now = await _database_now(session)
                usage = accrue_clock(usage, clock, now)
                clock = dict(clock)
                clock["since"] = now.isoformat()
                record["active_clock"] = clock
            marker = record.get("initial_context_reserved", False)
            if initial_context and type(marker) is not bool:
                raise ValueError("invalid initial context marker")
            if initial_context and marker:
                updated, result = usage, cast(T, None)
            else:
                updated, result = operation(usage)
                if initial_context:
                    record["initial_context_reserved"] = True
            record["budget"] = _dump(updated)
            review.usage = record
            return result

    async def start_active(self) -> None:
        """Start timing, recovering any prior worker's interval through its lease expiry."""
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            job = await session.get(Job, self._lease.job_id)
            if review is None or review.cancellation_requested:
                raise CancellationRequested("review cancellation requested")
            if job is None or job.lease_expires_at is None:
                raise ValueError("missing lease expiry")
            record = dict(review.usage or {})
            usage = _load(record.get("budget"))
            now = await _database_now(session)
            previous = record.get("active_clock")
            if previous is not None:
                if clock_owned(previous, self._lease):
                    raise ValueError("active clock already running")
                usage = accrue_clock(usage, previous, now)
            record["budget"] = _dump(usage)
            record["active_clock"] = {
                "job_id": str(self._lease.job_id),
                "attempt": self._lease.attempt,
                "since": now.isoformat(),
                "expires": job.lease_expires_at.isoformat(),
            }
            review.usage = record

    async def stop_active(self) -> None:
        """Persist elapsed time and pause the clock before a human wait."""
        async with self._leases.fenced_transaction(self._lease) as session:
            review = await session.get(Review, self._lease.review_id)
            if review is None:
                raise ValueError("review no longer exists")
            record = dict(review.usage or {})
            clock = record.get("active_clock")
            if clock is None or not clock_owned(clock, self._lease):
                raise ValueError("active clock is not owned by this lease")
            now = await _database_now(session)
            record["budget"] = _dump(accrue_clock(_load(record.get("budget")), clock, now))
            record.pop("active_clock")
            review.usage = record

    async def reserve_tool_attempt(self) -> None:
        await self._change(lambda usage: (reserve_tool_attempt(self._limits, usage), None))

    async def reserve_context_round(self) -> None:
        await self._change(lambda usage: (reserve_context_round(self._limits, usage), None))

    async def reserve_initial_context_round(self) -> None:
        """Reserve the initial round once, including after a worker crash."""
        await self._change(
            lambda usage: (reserve_context_round(self._limits, usage), None), initial_context=True
        )

    async def record_active_time(self, elapsed_milliseconds: int) -> None:
        await self._change(lambda usage: (account_active_time(usage, elapsed_milliseconds), None))

    async def remaining_active_milliseconds(self) -> int:
        return await self._change(
            lambda usage: (
                usage,
                max(0, self._limits.active_milliseconds - usage.active_milliseconds),
            )
        )

    async def reserve_model_attempt(
        self, *, input_tokens: int, output_tokens: int, reservation_id: UUID
    ) -> ModelReservation:
        return await self._change(
            lambda usage: reserve_model_attempt(
                self._limits,
                usage,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reservation_id=reservation_id,
            )
        )

    async def settle_model_attempt(
        self, reservation: ModelReservation, *, input_tokens: int, output_tokens: int
    ) -> None:
        await self._change(
            lambda usage: (
                settle_model_attempt(
                    usage, reservation, input_tokens=input_tokens, output_tokens=output_tokens
                ),
                None,
            )
        )
