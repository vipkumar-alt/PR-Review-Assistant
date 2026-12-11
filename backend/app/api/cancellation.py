"""Cancellation request endpoint; work remains cooperative."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.cancellation import request_cancellation
from app.services.deletion import DeletionConflictError, delete_local_review

router = APIRouter(prefix="/api/reviews", tags=["reviews"])


@router.post("/{review_id}/cancel", status_code=202)
async def cancel_review(review_id: UUID, request: Request) -> dict[str, str]:
    """Persist a cancellation request without waiting for active calls."""
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    if not await request_cancellation(factory, review_id):
        raise HTTPException(status_code=404, detail="review not found")
    return {"status": "accepted"}


@router.delete("/{review_id}", status_code=204, response_class=Response)
async def delete_review(review_id: UUID, request: Request) -> Response:
    """Remove local records and checkpoints without touching GitHub."""
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    try:
        deleted = await delete_local_review(
            request.app.state.database_engine,
            factory,
            review_id=review_id,
            checkpoint_url=request.app.state.settings.checkpoint_database_url,
        )
    except DeletionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(
            status_code=503, detail="local deletion could not be completed"
        ) from None
    if not deleted:
        raise HTTPException(status_code=404, detail="review not found")
    return Response(status_code=204)
