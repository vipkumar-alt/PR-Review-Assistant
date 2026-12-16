"""Guarded model and read-only tool dispatch using the durable budget ledger."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar
from uuid import uuid4

from app.integrations.groq_provider import GroqModelProvider, estimate_groq_input_allowance
from app.integrations.model_provider import ModelProvider, ModelRequest, ModelResponse
from app.services.budget_ledger import BudgetLedger
from app.services.budgets import BudgetExceeded
from app.services.cancellation import check_cancellation
from app.services.job_leases import JobLease, JobLeaseService

T = TypeVar("T")


class BudgetedDispatch:
    """Reserve before dispatch; a failed or uncertain model call retains its budget.

    Callers must supply a conservative input allowance that includes all message,
    tool-schema and protocol overhead. This wrapper does not estimate tokens.
    """

    def __init__(self, ledger: BudgetLedger, leases: JobLeaseService, lease: JobLease) -> None:
        self._ledger, self._leases, self._lease = ledger, leases, lease

    async def model(
        self, provider: ModelProvider, request: ModelRequest, *, input_token_allowance: int
    ) -> ModelResponse:
        reservation = await self._ledger.reserve_model_attempt(
            input_tokens=input_token_allowance,
            output_tokens=request.max_output_tokens,
            reservation_id=uuid4(),
        )
        await check_cancellation(self._leases, self._lease)
        remaining = await self._ledger.remaining_active_milliseconds()
        if not remaining:
            raise BudgetExceeded("time")
        async with asyncio.timeout(min(request.timeout_seconds, remaining / 1000)):
            response = await provider.review(request)
        if (
            response.usage.input_tokens > reservation.input_tokens
            or response.usage.output_tokens > reservation.output_tokens
        ):
            raise ValueError("model usage exceeds reserved allowance")
        if response.usage.estimated:
            # An estimate must not release unused tokens as though actual usage were known.
            return response
        await self._ledger.settle_model_attempt(
            reservation,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        return response

    async def groq_model(self, provider: GroqModelProvider, request: ModelRequest) -> ModelResponse:
        """Reserve the Groq adapter's conservative input estimate before dispatch."""
        return await self.model(
            provider, request, input_token_allowance=estimate_groq_input_allowance(request)
        )

    async def tool(self, operation: Callable[[], Awaitable[T]], *, timeout_seconds: float) -> T:
        """Count one tool attempt before starting it, including retries."""
        if timeout_seconds <= 0:
            raise ValueError("tool timeout must be positive")
        await self._ledger.reserve_tool_attempt()
        await check_cancellation(self._leases, self._lease)
        remaining = await self._ledger.remaining_active_milliseconds()
        if not remaining:
            raise BudgetExceeded("time")
        async with asyncio.timeout(min(timeout_seconds, remaining / 1000)):
            return await operation()

    async def before_github_attempt(self) -> None:
        """Per-attempt guard for GitHubReadClient's optional retry mechanism."""
        await self._ledger.reserve_tool_attempt()
        await check_cancellation(self._leases, self._lease)
        await self.remaining_seconds()

    async def reserve_initial_context_round(self) -> None:
        await self._ledger.reserve_initial_context_round()

    async def reserve_context_round(self) -> None:
        await self._ledger.reserve_context_round()

    async def remaining_seconds(self) -> float:
        remaining = await self._ledger.remaining_active_milliseconds()
        if not remaining:
            raise BudgetExceeded("time")
        return remaining / 1000
