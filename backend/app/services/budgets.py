"""Deterministic budget decisions; persistence and dispatch wiring are separate."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import Settings

BudgetKind = Literal[
    "time",
    "tool_calls",
    "model_calls",
    "context_rounds",
    "file_bytes",
    "context_bytes",
    "context_files",
    "input_tokens",
    "total_tokens",
    "model_capacity",
]


class BudgetExceeded(RuntimeError):
    """A pre-dispatch limit was exceeded; no operation should be started."""

    def __init__(self, kind: BudgetKind) -> None:
        self.kind = kind
        super().__init__(f"{kind} budget exhausted")


class BudgetLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_context_files: int = Field(gt=0)
    max_file_bytes: int = Field(gt=0)
    max_context_bytes: int = Field(gt=0)
    max_context_rounds: int = Field(gt=0)
    max_tool_calls: int = Field(gt=0)
    max_model_calls: int = Field(gt=0)
    max_input_tokens_per_call: int = Field(gt=0)
    max_total_tokens_per_review: int = Field(gt=0)
    model_context_tokens: int = Field(gt=0)
    active_milliseconds: int = Field(gt=0)

    @model_validator(mode="after")
    def valid_limits(self) -> BudgetLimits:
        if self.max_file_bytes > self.max_context_bytes:
            raise ValueError("file limit exceeds context byte limit")
        if self.max_input_tokens_per_call > self.max_total_tokens_per_review:
            raise ValueError("input limit exceeds review token limit")
        if self.max_input_tokens_per_call >= self.model_context_tokens:
            raise ValueError("model capacity must leave room for output")
        return self

    @classmethod
    def from_settings(cls, settings: Settings) -> BudgetLimits:
        if settings.model_context_tokens is None:
            raise ValueError("MODEL_CONTEXT_TOKENS must be configured for review execution")
        return cls(
            max_context_files=settings.max_context_files,
            max_file_bytes=settings.max_file_bytes,
            max_context_bytes=settings.max_context_bytes,
            max_context_rounds=settings.max_context_rounds,
            max_tool_calls=settings.max_tool_calls,
            max_model_calls=settings.max_model_calls,
            max_input_tokens_per_call=settings.max_input_tokens_per_call,
            max_total_tokens_per_review=settings.max_total_tokens_per_review,
            model_context_tokens=settings.model_context_tokens,
            active_milliseconds=settings.review_timeout_seconds * 1000,
        )


@dataclass(frozen=True, slots=True)
class ModelReservation:
    id: UUID
    input_tokens: int
    output_tokens: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.id, UUID)
            or type(self.input_tokens) is not int
            or type(self.output_tokens) is not int
            or self.input_tokens < 0
            or self.output_tokens < 1
        ):
            raise ValueError("invalid model reservation")


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    tool_calls: int = 0
    model_calls: int = 0
    context_rounds: int = 0
    committed_tokens: int = 0
    reservations: tuple[ModelReservation, ...] = ()
    active_milliseconds: int = 0

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value < 0
            for value in (
                self.tool_calls,
                self.model_calls,
                self.context_rounds,
                self.committed_tokens,
                self.active_milliseconds,
            )
        ):
            raise ValueError("budget usage must be nonnegative integers")
        if len({item.id for item in self.reservations}) != len(self.reservations):
            raise ValueError("duplicate model reservation")

    @property
    def reserved_tokens(self) -> int:
        return sum(item.input_tokens + item.output_tokens for item in self.reservations)


def _active(limits: BudgetLimits, usage: BudgetUsage) -> None:
    if usage.active_milliseconds >= limits.active_milliseconds:
        raise BudgetExceeded("time")


def account_active_time(usage: BudgetUsage, elapsed_milliseconds: int) -> BudgetUsage:
    if type(elapsed_milliseconds) is not int or elapsed_milliseconds < 0:
        raise ValueError("elapsed time must be a nonnegative integer")
    return replace(usage, active_milliseconds=usage.active_milliseconds + elapsed_milliseconds)


def reserve_tool_attempt(limits: BudgetLimits, usage: BudgetUsage) -> BudgetUsage:
    """Count every dispatch attempt, including retries, before it starts."""
    _active(limits, usage)
    if usage.tool_calls >= limits.max_tool_calls:
        raise BudgetExceeded("tool_calls")
    return replace(usage, tool_calls=usage.tool_calls + 1)


def reserve_context_round(limits: BudgetLimits, usage: BudgetUsage) -> BudgetUsage:
    _active(limits, usage)
    if usage.context_rounds >= limits.max_context_rounds:
        raise BudgetExceeded("context_rounds")
    return replace(usage, context_rounds=usage.context_rounds + 1)


def reserve_model_attempt(
    limits: BudgetLimits,
    usage: BudgetUsage,
    *,
    input_tokens: int,
    output_tokens: int,
    reservation_id: UUID,
) -> tuple[BudgetUsage, ModelReservation]:
    """Reserve the full requested allowance before sending any model request."""
    if (
        type(input_tokens) is not int
        or type(output_tokens) is not int
        or input_tokens < 0
        or output_tokens < 1
    ):
        raise ValueError("invalid token reservation")
    _active(limits, usage)
    if usage.model_calls >= limits.max_model_calls:
        raise BudgetExceeded("model_calls")
    if input_tokens > limits.max_input_tokens_per_call:
        raise BudgetExceeded("input_tokens")
    if input_tokens + output_tokens > limits.model_context_tokens:
        raise BudgetExceeded("model_capacity")
    reserved = input_tokens + output_tokens
    if (
        usage.committed_tokens + usage.reserved_tokens + reserved
        > limits.max_total_tokens_per_review
    ):
        raise BudgetExceeded("total_tokens")
    reservation = ModelReservation(reservation_id, input_tokens, output_tokens)
    return (
        replace(
            usage,
            model_calls=usage.model_calls + 1,
            reservations=(*usage.reservations, reservation),
        ),
        reservation,
    )


def settle_model_attempt(
    usage: BudgetUsage, reservation: ModelReservation, *, input_tokens: int, output_tokens: int
) -> BudgetUsage:
    """Release unused reservation only when trustworthy usage fits the reservation.

    Failed or ambiguous calls retain the full reservation across recovery.
    """
    if (
        type(input_tokens) is not int
        or type(output_tokens) is not int
        or input_tokens < 0
        or output_tokens < 0
        or input_tokens > reservation.input_tokens
        or output_tokens > reservation.output_tokens
    ):
        raise ValueError("model usage exceeds or invalidates reservation")
    if reservation not in usage.reservations:
        raise ValueError("model reservation is missing or already settled")
    return replace(
        usage,
        reservations=tuple(item for item in usage.reservations if item != reservation),
        committed_tokens=usage.committed_tokens + input_tokens + output_tokens,
    )


def check_context_admission(
    limits: BudgetLimits,
    usage: BudgetUsage,
    *,
    file_bytes: int,
    existing_files: int,
    existing_bytes: int,
    already_cached: bool,
) -> None:
    """Check unique source admission; cached content does not consume budget twice."""
    if any(
        type(value) is not int or value < 0
        for value in (file_bytes, existing_files, existing_bytes)
    ):
        raise ValueError("context sizes must be nonnegative integers")
    _active(limits, usage)
    if file_bytes > limits.max_file_bytes:
        raise BudgetExceeded("file_bytes")
    if existing_files > limits.max_context_files or (
        not already_cached and existing_files >= limits.max_context_files
    ):
        raise BudgetExceeded("context_files")
    if existing_bytes > limits.max_context_bytes or (
        not already_cached and existing_bytes + file_bytes > limits.max_context_bytes
    ):
        raise BudgetExceeded("context_bytes")
