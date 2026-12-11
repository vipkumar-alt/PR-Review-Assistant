"""Checkpoint setup and persistence against an explicitly selected test database."""

from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver


@pytest.mark.asyncio
async def test_initialized_checkpoint_persists() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        result = await (await conn.execute("SELECT current_database()")).fetchone()
        if not result or not result[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")

    thread_id = str(uuid.uuid4())
    async with AsyncPostgresSaver.from_conn_string(url) as saver:
        await saver.setup()
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        await saver.aput(
            config, empty_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {}
        )
        assert await saver.aget(config) is not None
        await saver.adelete_thread(thread_id)
