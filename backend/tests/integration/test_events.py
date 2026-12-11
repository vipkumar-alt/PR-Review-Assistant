"""Verify event ordering, review isolation, and SSE replay without external services."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from fastapi import Request
from sqlalchemy import delete, select

from app.api.events import review_events, stream_events
from app.db.events import append_event, list_events, prune_events
from app.db.models import Job, Review
from app.db.session import create_engine, create_session_factory


@pytest.mark.asyncio
async def test_replay_uses_cursor_and_review_id() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        result = await (await connection.execute("SELECT current_database()")).fetchone()
        if not result or not result[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    first, second = uuid4(), uuid4()
    try:
        async with factory.begin() as session:
            session.add_all(
                [
                    Review(id=first, pr_url="https://github.com/a/b/pull/1"),
                    Review(id=second, pr_url="https://github.com/a/b/pull/2"),
                ]
            )
            await session.flush()
            session.add(Job(review_id=first, kind="start", status="queued", action_key="start"))
            old = await append_event(
                session, review_id=first, event_type="queued", stage=None, payload={}
            )
            await append_event(
                session, review_id=second, event_type="other", stage=None, payload={}
            )
            new = await append_event(
                session, review_id=first, event_type="running", stage=None, payload={}
            )
            old_id, new_id = old.id, new.id
        async with factory() as session:
            events = await list_events(session, first, old_id)
            assert [event.id for event in events] == [new_id]
        request = cast(
            Request,
            SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(database_engine=engine)),
                is_disconnected=AsyncMock(return_value=False),
            ),
        )
        stream = stream_events(request, first, old_id)
        message = await anext(stream)
        await stream.aclose()
        assert message.startswith(f"id: {new_id}\nevent: progress\n")
        assert '"type":"running"' in message
        assert "other" not in message
        response = await review_events(first, request, str(old_id))
        iterator = response.body_iterator
        replay = await anext(iterator)
        assert isinstance(replay, str) and replay.startswith(f"id: {new_id}\n")
        await iterator.aclose()
        # Reconnection is observational: it does not claim, retry, or add jobs.
        response = await review_events(first, request, str(old_id))
        iterator = response.body_iterator
        assert (await anext(iterator)).startswith(f"id: {new_id}\n")
        await iterator.aclose()
        async with factory() as session:
            jobs = list(await session.scalars(select(Job).where(Job.review_id == first)))
            assert len(jobs) == 1 and jobs[0].status == "queued" and jobs[0].attempts == 0

        first_allocated = asyncio.Event()
        release_first = asyncio.Event()
        second_allocated = asyncio.Event()

        async def first_writer() -> None:
            async with factory.begin() as session:
                await append_event(
                    session, review_id=first, event_type="first", stage=None, payload={}
                )
                first_allocated.set()
                await release_first.wait()

        async def second_writer() -> None:
            await first_allocated.wait()
            async with factory.begin() as session:
                await append_event(
                    session, review_id=first, event_type="second", stage=None, payload={}
                )
                second_allocated.set()

        one = asyncio.create_task(first_writer())
        two = asyncio.create_task(second_writer())
        await asyncio.wait_for(first_allocated.wait(), 2)
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(second_allocated.wait(), 0.1)
        finally:
            release_first.set()
        await asyncio.gather(one, two)
        async with factory() as session:
            events = await list_events(session, first, new_id)
            assert [event.type for event in events] == ["first", "second"]
        async with factory.begin() as session:
            assert await prune_events(session, first, old_id) == old_id
        gap_stream = stream_events(request, first, 0)
        reset = await anext(gap_stream)
        assert reset == f'id: {old_id}\nevent: reset\ndata: {{"reason":"retention_gap"}}\n\n'
        replay = await anext(gap_stream)
        assert replay.startswith(f"id: {new_id}\nevent: progress\n")
        await gap_stream.aclose()
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([first, second])))
        await engine.dispose()
