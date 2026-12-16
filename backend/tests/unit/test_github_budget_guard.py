"""GitHub attempts cannot start after the active budget or lease is exhausted."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services.budget_dispatch import BudgetedDispatch
from app.services.budgets import BudgetExceeded
from app.services.cancellation import CancellationRequested
from app.services.github import GitHubReadClient, PullRequestIdentity


@pytest.mark.asyncio
async def test_retry_checks_time_before_each_request(monkeypatch) -> None:
    ledger = SimpleNamespace(
        reserve_tool_attempt=AsyncMock(),
        remaining_active_milliseconds=AsyncMock(side_effect=[100, 0]),
    )
    monkeypatch.setattr("app.services.budget_dispatch.check_cancellation", AsyncMock())
    dispatch = BudgetedDispatch(ledger, None, None)
    calls = 0

    async def fake(request):
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        github = GitHubReadClient(
            client, max_attempts=3, before_attempt=dispatch.before_github_attempt
        )
        with pytest.raises(BudgetExceeded, match="time"):
            await github.get_pull_request(PullRequestIdentity("a", "b", 1))
    assert calls == 1 and ledger.reserve_tool_attempt.await_count == 2


@pytest.mark.asyncio
async def test_cancelled_attempt_does_not_dispatch(monkeypatch) -> None:
    ledger = SimpleNamespace(
        reserve_tool_attempt=AsyncMock(), remaining_active_milliseconds=AsyncMock()
    )
    monkeypatch.setattr(
        "app.services.budget_dispatch.check_cancellation",
        AsyncMock(side_effect=CancellationRequested("cancelled")),
    )
    dispatch = BudgetedDispatch(ledger, None, None)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: pytest.fail("unexpected request"))
    ) as client:
        github = GitHubReadClient(client, before_attempt=dispatch.before_github_attempt)
        with pytest.raises(CancellationRequested):
            await github.get_pull_request(PullRequestIdentity("a", "b", 1))
    ledger.remaining_active_milliseconds.assert_not_awaited()
