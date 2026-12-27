"""Validated review contracts and checkpoint-safe graph state.

State contains references and counters, not source text, model messages, clients,
or credentials. The workflow must persist referenced artifacts separately.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.changed_files import _validate_relative_path


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SourceLocation(Contract):
    repository_id: int = Field(gt=0)
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    path: str = Field(min_length=1, max_length=4096)
    side: Literal["LEFT", "RIGHT"]
    start_line: int = Field(ge=1, le=2**31 - 1)
    end_line: int = Field(ge=1, le=2**31 - 1)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        return _validate_relative_path(value)

    @model_validator(mode="after")
    def valid_range(self) -> SourceLocation:
        if self.end_line < self.start_line:
            raise ValueError("invalid source range")
        return self


class EvidenceReference(Contract):
    """A claimed range; L06 must verify it against actual cached evidence."""

    source: SourceLocation
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CandidateFinding(Contract):
    category: Literal["correctness", "security", "maintainability", "performance"]
    severity: Literal["high", "medium", "low"]
    title: str = Field(min_length=1, max_length=300)
    explanation: str = Field(min_length=1, max_length=4000)
    failure_scenario: str = Field(min_length=1, max_length=4000)
    suggested_fix: str = Field(min_length=1, max_length=4000)
    confidence: Literal["high", "medium", "low"]
    confidence_rationale: str = Field(min_length=1, max_length=2000)
    location: SourceLocation
    evidence: tuple[EvidenceReference, ...] = Field(min_length=1, max_length=20)

    @field_validator(
        "title", "explanation", "failure_scenario", "suggested_fix", "confidence_rationale"
    )
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("finding text must not be blank")
        return value


class ReviewOutput(Contract):
    """Either explicit no-findings or one or more unverified candidates."""

    outcome: Literal["findings", "no_findings"]
    findings: tuple[CandidateFinding, ...] = Field(max_length=100)

    @model_validator(mode="after")
    def outcome_matches_findings(self) -> ReviewOutput:
        if (self.outcome == "findings") != bool(self.findings):
            raise ValueError("outcome and findings do not agree")
        return self


SpecialistRole = Literal["general", "security", "code_quality", "performance"]


class AgentExecutionStatus(Contract):
    role: SpecialistRole
    status: Literal["selected", "running", "completed", "failed", "skipped"]
    duration_ms: int = Field(default=0, ge=0)
    findings: int = Field(default=0, ge=0)
    error_kind: str | None = Field(default=None, max_length=100)


class SpecialistOutput(Contract):
    role: SpecialistRole
    findings: tuple[CandidateFinding, ...] = Field(default=(), max_length=100)


class OrchestratorPlan(Contract):
    selected: tuple[SpecialistRole, ...] = Field(min_length=1, max_length=4)
    reasons: dict[str, str] = Field(default_factory=dict)


class SnapshotIdentity(Contract):
    base_repository_id: int = Field(gt=0)
    head_repository_id: int = Field(gt=0)
    base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    merge_base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class Counters(Contract):
    context_rounds: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    model_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    active_milliseconds: int = Field(default=0, ge=0)


def merge_references(left: tuple[UUID, ...], right: tuple[UUID, ...]) -> tuple[UUID, ...]:
    """Accumulate references deterministically without duplicating replayed IDs."""
    return tuple(dict.fromkeys((*left, *right)))


class ReviewState(Contract):
    """Only validated, non-content identifiers and counters belong in checkpoints."""

    review_id: UUID
    thread_id: UUID
    snapshot: SnapshotIdentity | None = None
    eligible_file_ids: Annotated[tuple[UUID, ...], merge_references] = ()
    evidence_ids: Annotated[tuple[UUID, ...], merge_references] = ()
    message_ids: Annotated[tuple[UUID, ...], merge_references] = ()
    finding_ids: Annotated[tuple[UUID, ...], merge_references] = ()
    counters: Counters = Field(default_factory=Counters)
    draft_revision: int = Field(default=0, ge=0)
    decision_id: UUID | None = None
    coverage_id: UUID | None = None
    error_code: Literal["unsupported", "provider_error", "budget_exhausted", "stale"] | None = None

    @model_validator(mode="after")
    def thread_matches_review(self) -> ReviewState:
        if self.thread_id != self.review_id:
            raise ValueError("review thread must match review ID")
        return self
