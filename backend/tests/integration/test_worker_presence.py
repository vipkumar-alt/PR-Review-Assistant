"""Worker availability expires and updates independently of active jobs."""

import asyncio
import os
from datetime import timedelta
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import func, update

from app.db.models import WorkerHeartbeat
from app.db.session import create_engine
from app.main import create_app
from app.services.worker_presence import heartbeat, remove_heartbeat
from app.worker import serve


@pytest.mark.asyncio
async def test_worker_presence_expiry_and_busy_worker(settings, monkeypatch) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        row = await (await conn.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    app = create_app(settings)
    app.state.database_engine = engine
    worker_id = uuid4()
    started, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def busy(*args, **kwargs):
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr("app.worker.dispatch_one", busy)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        try:
            assert (await client.get("/api/health/ready")).json()["worker"] == "unavailable"
            await heartbeat(engine, worker_id)
            assert (await client.get("/api/health/ready")).json()["worker"] == "available"
            async with engine.begin() as connection:
                await connection.execute(
                    update(WorkerHeartbeat)
                    .where(WorkerHeartbeat.id == worker_id)
                    .values(expires_at=func.clock_timestamp() - timedelta(seconds=1))
                )
            assert (await client.get("/api/health/ready")).json()["worker"] == "unavailable"
            await remove_heartbeat(engine, worker_id)
            task = asyncio.create_task(serve(engine, {"start": busy}, stop, poll_seconds=0.1))
            await asyncio.wait_for(started.wait(), 5)
            for _ in range(50):
                if (await client.get("/api/health/ready")).json()["worker"] == "available":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("busy worker did not report presence")
            stop.set()
            release.set()
            await asyncio.wait_for(task, 5)
            assert (await client.get("/api/health/ready")).json()["worker"] == "unavailable"
        finally:
            await remove_heartbeat(engine, worker_id)
            await engine.dispose()
