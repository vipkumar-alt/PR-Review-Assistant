"""Persist an explicit local decision and enqueue resumption atomically."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.decisions import DecisionConflictError, ReviewNotFoundError, save_local_decision
from app.services.publication_decisions import (
    PublicationDecisionConflict,
    PublicationDisabled,
    freeze_publication_decision,
)

router = APIRouter(prefix="/api/reviews", tags=["reviews"])


class DecisionRequest(BaseModel):
    """A decision references saved content, never a browser-supplied payload."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["save", "publish"]
    draft_revision: int = Field(ge=0, strict=True)
    finding_ids: list[str] = Field(max_length=100)
    idempotency_key: str = Field(min_length=1, max_length=255)


class DecisionResponse(BaseModel):
    decision_id: UUID


class PublicationDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["publish"]
    draft_revision: int = Field(ge=0, strict=True)
    finding_ids: list[str] = Field(min_length=1, max_length=100)
    idempotency_key: str = Field(min_length=1, max_length=255)
    preview_id: UUID
    confirmation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: Literal[True]


@router.post(
    "/{review_id}/decision/publish",
    status_code=202,
    response_model=DecisionResponse,
)
async def publish_decision(
    review_id: UUID,
    body: PublicationDecisionRequest,
    request: Request,
) -> DecisionResponse:
    """Freeze an exact preview and queue guarded publication."""
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        decision_id = await freeze_publication_decision(
            factory,
            review_id=review_id,
            draft_revision=body.draft_revision,
            finding_ids=body.finding_ids,
            preview_id=body.preview_id,
            confirmation_sha256=body.confirmation_sha256,
            idempotency_key=body.idempotency_key,
            confirmed=body.confirmed,
            publication_enabled=request.app.state.settings.enable_github_publish,
        )
    except PublicationDisabled:
        raise HTTPException(status_code=403, detail="publication is not available") from None
    except PublicationDecisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return DecisionResponse(decision_id=decision_id)


@router.post("/{review_id}/decision", status_code=202, response_model=DecisionResponse)
async def decide(review_id: UUID, body: DecisionRequest, request: Request) -> DecisionResponse:
    """Freeze a save-local decision and enqueue its durable resume job."""
    if body.action == "publish":
        raise HTTPException(status_code=403, detail="publication is not available")
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        decision_id = await save_local_decision(
            factory,
            review_id=review_id,
            draft_revision=body.draft_revision,
            finding_ids=body.finding_ids,
            idempotency_key=body.idempotency_key,
        )
    except ReviewNotFoundError:
        raise HTTPException(status_code=404, detail="review not found") from None
    except DecisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid decision") from None
    return DecisionResponse(decision_id=decision_id)
