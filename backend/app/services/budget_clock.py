"""Validated active-clock metadata stored with the durable budget ledger."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from uuid import UUID

from app.services.budgets import BudgetUsage, account_active_time
from app.services.job_leases import JobLease


def load_clock(value: Any) -> tuple[UUID, int, datetime, datetime]:
    if not isinstance(value, dict) or set(value) != {"job_id", "attempt", "since", "expires"}:
        raise ValueError("invalid persisted active clock")
    try:
        job = UUID(value["job_id"])
        attempt = value["attempt"]
        since = datetime.fromisoformat(value["since"])
        expires = datetime.fromisoformat(value["expires"])
        if (
            type(attempt) is not int
            or attempt < 1
            or since.tzinfo is None
            or expires.tzinfo is None
            or expires < since
        ):
            raise ValueError
        return job, attempt, since, expires
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("invalid persisted active clock") from None


def clock_owned(value: Any, lease: JobLease) -> bool:
    job, attempt, _, _ = load_clock(value)
    return job == lease.job_id and attempt == lease.attempt


def accrue_clock(usage: BudgetUsage, value: Any, until: datetime) -> BudgetUsage:
    """Conservatively count until the previous lease expires, not through downtime."""
    _, _, since, expires = load_clock(value)
    end = min(until, expires)
    if end < since:
        raise ValueError("active clock moved backwards")
    elapsed = math.ceil((end - since).total_seconds() * 1000)
    return account_active_time(usage, elapsed)
