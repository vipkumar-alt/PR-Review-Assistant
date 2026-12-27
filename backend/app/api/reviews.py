"""Read-only review snapshots for SSE recovery and future detail views."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    Decision,
    Finding,
    Job,
    PublicationAttempt,
    RetrievedRange,
    Review,
    ReviewFile,
    SourceOutcome,
)
from app.services.evidence import EvidenceNotFound, EvidenceUnavailable, read_evidence
from app.services.finding_edits import (
    FindingChanges,
    FindingEditConflict,
    FindingNotFound,
    edit_finding,
)
from app.services.github import InvalidPullRequestUrl, parse_pull_request_url
from app.services.publication_preview import (
    PreviewConflict,
    PreviewNotFound,
    build_publication_preview,
)
from app.services.publication_resolution import (
    ResolutionConflict,
    ResolutionNotFound,
    attest_not_published,
)
from app.services.submission import RetryConflict, RetryNotFound, retry_review, submit_review

router = APIRouter(prefix="/api/reviews", tags=["reviews"])

ReviewStatus = Literal[
    "queued",
    "running",
    "awaiting_approval",
    "completed",
    "failed",
    "cancelled",
    "unsupported",
    "stale",
]


class SubmitReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pr_url: str = Field(min_length=1, max_length=500)


class SubmitReviewResponse(BaseModel):
    review_id: UUID


class RetryReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=1, max_length=255)


@router.post("/{review_id}/retry", status_code=202, response_model=SubmitReviewResponse)
async def retry_failed_review(
    review_id: UUID, body: RetryReviewRequest, request: Request
) -> SubmitReviewResponse:
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        new_id = await retry_review(
            factory,
            previous_id=review_id,
            idempotency_key=body.idempotency_key,
            model=request.app.state.settings.llm_model,
        )
    except RetryNotFound:
        raise HTTPException(status_code=404, detail="review not found") from None
    except RetryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return SubmitReviewResponse(review_id=new_id)


class FindingPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_revision: int = Field(ge=1, strict=True)
    disposition: Literal["pending", "accepted", "dismissed", "edited"]
    changes: FindingChanges = Field(default_factory=FindingChanges)


class FindingPatchResponse(BaseModel):
    draft_revision: int


class PublicationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_revision: int = Field(ge=1, strict=True)
    finding_ids: list[str] = Field(min_length=1, max_length=100)
    preview_id: UUID


class PublicationPreviewResponse(BaseModel):
    review_id: UUID
    preview_id: UUID
    draft_revision: int
    finding_ids: list[str]
    snapshot: dict[str, Any]
    payload: dict[str, Any]
    payload_sha256: str
    confirmation_sha256: str


class PublicationResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    confirmed_verified_not_published: Literal[True]

    @field_validator("confirmed_verified_not_published", mode="before")
    @classmethod
    def require_explicit_confirmation(cls, value: object) -> object:
        if value is not True:
            raise ValueError("explicit confirmation is required")
        return value


@router.post(
    "/{review_id}/publication-attempts/{attempt_id}/resolve",
    status_code=204,
    response_class=Response,
)
async def resolve_publication(
    review_id: UUID, attempt_id: UUID, body: PublicationResolutionRequest, request: Request
) -> Response:
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        await attest_not_published(
            factory,
            review_id=review_id,
            attempt_id=attempt_id,
            payload_sha256=body.payload_sha256,
            head_sha=body.head_sha,
        )
    except ResolutionNotFound:
        raise HTTPException(status_code=404, detail="publication attempt not found") from None
    except ResolutionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return Response(status_code=204)


@router.post("/{review_id}/publication-preview", response_model=PublicationPreviewResponse)
async def publication_preview(
    review_id: UUID, body: PublicationPreviewRequest, request: Request
) -> PublicationPreviewResponse:
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        result = await build_publication_preview(
            factory,
            review_id=review_id,
            draft_revision=body.draft_revision,
            finding_ids=body.finding_ids,
            preview_id=body.preview_id,
        )
    except PreviewNotFound:
        raise HTTPException(status_code=404, detail="review not found") from None
    except PreviewConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return PublicationPreviewResponse.model_validate(result)


@router.patch("/{review_id}/findings/{finding_id}", response_model=FindingPatchResponse)
async def patch_finding(
    review_id: UUID, finding_id: str, body: FindingPatchRequest, request: Request
) -> FindingPatchResponse:
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        revision = await edit_finding(
            factory,
            review_id=review_id,
            finding_id=finding_id,
            expected_revision=body.draft_revision,
            disposition=body.disposition,
            changes=body.changes,
        )
    except FindingNotFound:
        raise HTTPException(status_code=404, detail="finding not found") from None
    except FindingEditConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid finding edit") from None
    return FindingPatchResponse(draft_revision=revision)


class ReviewHistoryItem(BaseModel):
    id: UUID
    pr_url: str
    status: str
    created_at: datetime


class ReviewHistory(BaseModel):
    items: list[ReviewHistoryItem]
    next_offset: int | None


@router.post("", status_code=202, response_model=SubmitReviewResponse)
async def create_review(body: SubmitReviewRequest, request: Request) -> SubmitReviewResponse:
    try:
        url = parse_pull_request_url(body.pr_url).canonical_url
    except InvalidPullRequestUrl:
        raise HTTPException(status_code=422, detail="invalid pull request URL") from None
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    review_id = await submit_review(factory, pr_url=url, model=request.app.state.settings.llm_model)
    return SubmitReviewResponse(review_id=review_id)


@router.get("", response_model=ReviewHistory)
async def list_reviews(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100_000),
    status: ReviewStatus | None = None,
) -> ReviewHistory:
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    async with factory() as session:
        query = select(Review).where(Review.deletion_requested.is_(False))
        if status is not None:
            query = query.where(Review.status == status)
        rows = list(
            await session.scalars(
                query.order_by(Review.created_at.desc(), Review.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        )
    return ReviewHistory(
        items=[
            ReviewHistoryItem(
                id=row.id, pr_url=row.pr_url, status=row.status, created_at=row.created_at
            )
            for row in rows[:limit]
        ],
        next_offset=offset + limit if len(rows) > limit and offset + limit <= 100_000 else None,
    )


class FindingSnapshot(BaseModel):
    stable_id: str
    severity: str
    category: str
    disposition: str
    original: dict[str, Any]
    current: dict[str, Any]
    location: dict[str, Any]
    evidence: list[Any]


class PublicationSnapshot(BaseModel):
    id: UUID
    status: str
    payload_sha256: str
    resolution: str | None
    resolution_available: bool
    github_review_id: str | None
    github_url: str | None
    error: str | None
    finding_ids: list[str]


async def publication_attempt_snapshots(
    *,
    session: AsyncSession,
    attempts: list[PublicationAttempt],
    review: Review,
    active_jobs: bool,
    jobs: list[Job],
) -> list[PublicationSnapshot]:
    snapshots: list[PublicationSnapshot] = []
    for attempt in attempts:
        decision = await session.get(Decision, attempt.decision_id)
        selected_ids: list[str] = []
        if decision is not None:
            content = decision.frozen_content
            ids = content.get("selected_ids")
            if isinstance(ids, list) and all(isinstance(item, str) for item in ids):
                selected_ids = ids
        snapshots.append(
            PublicationSnapshot(
                id=attempt.id,
                status=attempt.status,
                payload_sha256=attempt.payload_hash,
                resolution=(
                    attempt.error if attempt.error == "operator_attested_not_published" else None
                ),
                resolution_available=(
                    attempt.status == "unknown"
                    and review.publication_status == "unknown"
                    and not review.deletion_requested
                    and not active_jobs
                    and any(
                        job.kind == "reconcile"
                        and job.action_key == f"reconcile:{attempt.id}"
                        and job.status == "completed"
                        for job in jobs
                    )
                ),
                github_review_id=attempt.github_review_id,
                github_url=attempt.github_url,
                error=attempt.error,
                finding_ids=selected_ids,
            )
        )
    return snapshots


class FileCoverage(BaseModel):
    path: str
    side: str
    skip_reason: str | None
    scope_status: str | None


class SourceLimitation(BaseModel):
    path: str
    side: str
    status: str
    repository_id: str
    revision: str
    failure_kind: str | None


class EvidenceReferenceSnapshot(BaseModel):
    id: UUID
    repository_id: str
    revision: str
    path: str
    start_line: int
    end_line: int
    content_sha256: str


class NumberedEvidenceLine(BaseModel):
    number: int
    text: str


class EvidenceSnapshot(EvidenceReferenceSnapshot):
    lines: list[NumberedEvidenceLine]


class ReviewSnapshot(BaseModel):
    id: UUID
    previous_review_id: UUID | None
    pr_url: str
    status: str
    error: str | None
    error_detail: str | None
    draft_revision: int
    decision_recorded: bool
    snapshot: dict[str, str | None]
    coverage: dict[str, Any] | None
    files: list[FileCoverage]
    source_limitations: list[SourceLimitation]
    evidence_ranges: list[EvidenceReferenceSnapshot]
    model: str | None
    usage: dict[str, Any] | None
    publication_status: str
    cancellation_requested: bool
    deletion_requested: bool
    findings: list[FindingSnapshot]
    publication_attempts: list[PublicationSnapshot]


@router.get("/{review_id}", response_model=ReviewSnapshot)
async def get_review(review_id: UUID, request: Request) -> ReviewSnapshot:
    """Return the persisted snapshot without starting or resuming work."""
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None:
            raise HTTPException(status_code=404, detail="review not found")
        findings = list(
            await session.scalars(
                select(Finding)
                .where(
                    Finding.review_id == review_id,
                    Finding.draft_revision == review.draft_revision,
                    Finding.draft_revision > 0,
                )
                .order_by(Finding.stable_id)
            )
        )
        decision_recorded = bool(
            await session.scalar(
                select(Decision.id)
                .where(
                    Decision.review_id == review_id,
                    Decision.draft_revision == review.draft_revision,
                    Decision.action == "save",
                )
                .limit(1)
            )
        )
        attempts = list(
            await session.scalars(
                select(PublicationAttempt)
                .where(PublicationAttempt.review_id == review_id)
                .order_by(PublicationAttempt.id)
            )
        )
        jobs = list(await session.scalars(select(Job).where(Job.review_id == review_id)))
        active_jobs = any(job.status == "running" for job in jobs)
        files = list(
            await session.scalars(
                select(ReviewFile)
                .where(ReviewFile.review_id == review_id)
                .order_by(ReviewFile.path, ReviewFile.side)
            )
        )
        limitations = list(
            await session.scalars(
                select(SourceOutcome)
                .where(SourceOutcome.review_id == review_id, SourceOutcome.status != "available")
                .order_by(SourceOutcome.path, SourceOutcome.side)
            )
        )
        ranges = list(
            await session.scalars(
                select(RetrievedRange)
                .where(RetrievedRange.review_id == review_id)
                .order_by(RetrievedRange.path, RetrievedRange.revision, RetrievedRange.start_line)
            )
        )
        return ReviewSnapshot(
            id=review.id,
            previous_review_id=review.previous_review_id,
            pr_url=review.pr_url,
            status=review.status,
            error=review.error,
            error_detail=(review.usage or {}).get("failure_budget_kind")
            if review.error == "budget_exhausted"
            else (review.usage or {}).get("failure_provider_kind")
            if review.error == "model_error"
            else None,
            draft_revision=review.draft_revision,
            decision_recorded=decision_recorded,
            snapshot={
                "repo_identity": review.repo_identity,
                "base_sha": review.base_sha,
                "merge_base_sha": review.merge_base_sha,
                "head_sha": review.head_sha,
            },
            coverage=review.coverage,
            files=[
                FileCoverage(
                    path=f.path,
                    side=f.side,
                    skip_reason=f.skip_reason,
                    scope_status=f.scope_data.get("status") if f.scope_data else None,
                )
                for f in files
            ],
            source_limitations=[
                SourceLimitation(
                    path=item.path,
                    side=item.side,
                    status=item.status,
                    repository_id=item.source_repo,
                    revision=item.revision,
                    failure_kind=item.failure_kind,
                )
                for item in limitations
            ],
            evidence_ranges=[
                EvidenceReferenceSnapshot(
                    id=item.id,
                    repository_id=item.source_repo,
                    revision=item.revision,
                    path=item.path,
                    start_line=item.start_line,
                    end_line=item.end_line,
                    content_sha256=item.content_hash,
                )
                for item in ranges
            ],
            model=review.model,
            usage=review.usage,
            publication_status=review.publication_status,
            cancellation_requested=review.cancellation_requested,
            deletion_requested=review.deletion_requested,
            findings=[
                FindingSnapshot(
                    stable_id=f.stable_id,
                    severity=f.severity,
                    category=f.category,
                    disposition=f.disposition,
                    original=f.original,
                    current=f.current,
                    location=f.location,
                    evidence=f.evidence,
                )
                for f in findings
            ],
            publication_attempts=await publication_attempt_snapshots(
                session=session,
                attempts=attempts,
                review=review,
                active_jobs=active_jobs,
                jobs=jobs,
            ),
        )


@router.get("/{review_id}/evidence/{evidence_id}", response_model=EvidenceSnapshot)
async def get_evidence(review_id: UUID, evidence_id: UUID, request: Request) -> EvidenceSnapshot:
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        evidence = await read_evidence(factory, review_id, evidence_id)
    except EvidenceNotFound:
        raise HTTPException(status_code=404, detail="evidence not found") from None
    except EvidenceUnavailable:
        raise HTTPException(status_code=409, detail="evidence is unavailable") from None
    return EvidenceSnapshot(
        id=evidence.id,
        repository_id=evidence.repository_id,
        revision=evidence.revision,
        path=evidence.path,
        start_line=evidence.start_line,
        end_line=evidence.end_line,
        content_sha256=evidence.content_sha256,
        lines=[
            NumberedEvidenceLine(number=evidence.start_line + index, text=line)
            for index, line in enumerate(evidence.lines)
        ],
    )
