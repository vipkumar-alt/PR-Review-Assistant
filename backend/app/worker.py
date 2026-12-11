"""Dedicated worker process and cooperative job-dispatch loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.observability.logging import configure_logging
from app.services.job_leases import JobLeaseService
from app.services.worker_dispatch import JobHandler, dispatch_one


async def serve(
    engine: AsyncEngine,
    handlers: Mapping[str, JobHandler],
    stop: asyncio.Event,
    *,
    poll_seconds: float = 1.0,
    lease_seconds: int = 30,
    heartbeat_seconds: float = 5.0,
) -> None:
    """Poll supported jobs sequentially; leave work for recovery after failures."""

    if poll_seconds <= 0 or lease_seconds <= 0 or not 0 < heartbeat_seconds < lease_seconds / 2:
        raise ValueError("invalid worker polling or lease settings")
    leases = JobLeaseService(create_session_factory(engine))
    owner = str(uuid4())
    logger = logging.getLogger(__name__)
    while not stop.is_set():
        try:
            dispatched = await dispatch_one(
                engine,
                leases,
                handlers,
                owner=owner,
                lease_seconds=lease_seconds,
                heartbeat_seconds=heartbeat_seconds,
            )
        except Exception:
            # Do not log provider exceptions, which can contain credentials or source.
            logger.error("job dispatch failed; lease will be recovered after expiry")
            dispatched = False
        if not dispatched:
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except TimeoutError:
                pass


async def run() -> None:
    """Run the worker without claiming unsupported jobs until handlers exist."""

    settings = get_settings()
    engine = create_engine(settings.database_url)
    logging.getLogger(__name__).info("worker started; no review handlers are available yet")
    try:
        await serve(engine, {}, asyncio.Event())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    configure_logging()
    asyncio.run(run())
