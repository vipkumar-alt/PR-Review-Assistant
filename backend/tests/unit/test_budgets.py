"""Budget decisions are deterministic and require no external services."""

from dataclasses import replace
from uuid import uuid4

import pytest

from app.config import Settings
from app.services.budgets import (
    BudgetExceeded,
    BudgetLimits,
    BudgetUsage,
    account_active_time,
    check_context_admission,
    reserve_context_round,
    reserve_model_attempt,
    reserve_tool_attempt,
    settle_model_attempt,
)


@pytest.fixture
def limits() -> BudgetLimits:
    return BudgetLimits(
        max_context_files=2,
        max_file_bytes=10,
        max_context_bytes=15,
        max_context_rounds=1,
        max_tool_calls=2,
        max_model_calls=2,
        max_input_tokens_per_call=10,
        max_total_tokens_per_review=30,
        model_context_tokens=15,
        active_milliseconds=100,
    )


def test_tool_retries_and_rounds_count_before_dispatch(limits: BudgetLimits) -> None:
    usage = reserve_tool_attempt(limits, BudgetUsage())
    usage = reserve_tool_attempt(limits, usage)
    with pytest.raises(BudgetExceeded, match="tool_calls"):
        reserve_tool_attempt(limits, usage)
    usage = reserve_context_round(limits, usage)
    with pytest.raises(BudgetExceeded, match="context_rounds"):
        reserve_context_round(limits, usage)
    with pytest.raises(BudgetExceeded, match="time"):
        reserve_tool_attempt(limits, account_active_time(BudgetUsage(), 100))


def test_model_reservations_survive_failures_and_settle_once(limits: BudgetLimits) -> None:
    usage, first = reserve_model_attempt(
        limits, BudgetUsage(), input_tokens=10, output_tokens=5, reservation_id=uuid4()
    )
    usage, second = reserve_model_attempt(
        limits, usage, input_tokens=10, output_tokens=5, reservation_id=uuid4()
    )
    assert usage.model_calls == 2 and usage.reserved_tokens == 30
    usage = settle_model_attempt(usage, first, input_tokens=8, output_tokens=2)
    assert usage.committed_tokens == 10 and usage.reserved_tokens == 15
    with pytest.raises(ValueError, match="already settled"):
        settle_model_attempt(usage, first, input_tokens=8, output_tokens=2)
    with pytest.raises(ValueError, match="reservation"):
        settle_model_attempt(usage, second, input_tokens=11, output_tokens=0)
    with pytest.raises(BudgetExceeded, match="model_calls"):
        reserve_model_attempt(
            limits, usage, input_tokens=1, output_tokens=1, reservation_id=uuid4()
        )


@pytest.mark.parametrize(
    ("input_tokens", "output_tokens", "kind"),
    [
        (11, 1, "input_tokens"),
        (10, 6, "model_capacity"),
    ],
)
def test_model_capacity_prevents_dispatch(
    limits: BudgetLimits, input_tokens: int, output_tokens: int, kind: str
) -> None:
    with pytest.raises(BudgetExceeded) as error:
        reserve_model_attempt(
            limits,
            BudgetUsage(),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reservation_id=uuid4(),
        )
    assert error.value.kind == kind


def test_reservations_count_against_total_budget(limits: BudgetLimits) -> None:
    usage = replace(BudgetUsage(), committed_tokens=20)
    with pytest.raises(BudgetExceeded, match="total_tokens"):
        reserve_model_attempt(
            limits, usage, input_tokens=8, output_tokens=3, reservation_id=uuid4()
        )


def test_context_budget_counts_unique_cache_entries(limits: BudgetLimits) -> None:
    usage = BudgetUsage()
    check_context_admission(
        limits, usage, file_bytes=5, existing_files=2, existing_bytes=15, already_cached=True
    )
    with pytest.raises(BudgetExceeded, match="context_files"):
        check_context_admission(
            limits, usage, file_bytes=1, existing_files=2, existing_bytes=14, already_cached=False
        )
    with pytest.raises(BudgetExceeded, match="context_bytes"):
        check_context_admission(
            limits, usage, file_bytes=6, existing_files=1, existing_bytes=10, already_cached=False
        )
    with pytest.raises(BudgetExceeded, match="file_bytes"):
        check_context_admission(
            limits, usage, file_bytes=11, existing_files=0, existing_bytes=0, already_cached=False
        )


def test_settings_need_explicit_model_capacity(settings: Settings) -> None:
    with pytest.raises(ValueError, match="MODEL_CONTEXT_TOKENS"):
        BudgetLimits.from_settings(settings.model_copy(update={"model_context_tokens": None}))
    configured = settings.model_copy(update={"model_context_tokens": 32_000})
    assert BudgetLimits.from_settings(configured).model_context_tokens == 32_000
