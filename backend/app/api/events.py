"""Observational SSE replay of stored review events."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.events import list_events
from app.db.models import Review

router = APIRouter(prefix="/api/reviews", tags=["events"])


async def stream_events(request: Request, review_id: UUID, after_id: int) -> AsyncIterator[str]:
    """Read stored events only; client reconnect never schedules work."""
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    cursor = after_id
    while not await request.is_disconnected():
        async with factory.begin() as session:
            # Lock the review while reading its watermark and events so a
            # concurrent prune cannot create an invisible gap in this batch.
            review = await session.scalar(
                select(Review).where(Review.id == review_id).with_for_update()
            )
            if review is None:
                return
            floor = review.events_pruned_through
            events = await list_events(session, review_id, cursor)
        if cursor < floor:
            # The client must reload the review snapshot before applying later
            # events. Advance the browser cursor to avoid repeated reset loops.
            cursor = floor
            yield f'id: {floor}\nevent: reset\ndata: {{"reason":"retention_gap"}}\n\n'
            continue
        if events:
            for event in events:
                cursor = event.id
                data = json.dumps(
                    {
                        "type": event.type,
                        "stage": event.stage,
                        "payload": event.payload,
                        "created_at": event.created_at.isoformat(),
                    },
                    separators=(",", ":"),
                )
                yield f"id: {cursor}\nevent: progress\ndata: {data}\n\n"
        else:
            yield ": heartbeat\n\n"
            await asyncio.sleep(5)


@router.get("/{review_id}/events")
async def review_events(
    review_id: UUID, request: Request, last_event_id: str | None = Header(default=None)
) -> StreamingResponse:
    """Replay a review's events after the browser's Last-Event-ID."""
    if last_event_id is not None and (
        not last_event_id.isascii() or not last_event_id.isdecimal() or len(last_event_id) > 19
    ):
        raise HTTPException(status_code=422, detail="invalid event cursor")
    cursor = int(last_event_id) if last_event_id is not None else 0
    if cursor > 2**63 - 1:
        raise HTTPException(status_code=422, detail="invalid event cursor")
    factory = async_sessionmaker(request.app.state.database_engine, expire_on_commit=False)
    async with factory() as session:
        if await session.get(Review, review_id) is None:
            raise HTTPException(status_code=404, detail="review not found")
    return StreamingResponse(
        stream_events(request, review_id, cursor),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
