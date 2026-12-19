"""Dedicated worker process and cooperative job-dispatch loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.integrations.groq_provider import GroqModelProvider
from app.observability.langsmith import configure_langsmith
from app.observability.logging import configure_logging
from app.services.job_leases import JobLeaseService
from app.services.publication_reconciliation import reconciliation_handler
from app.services.publication_recovery import recover_abandoned_publication
from app.services.publication_worker import publication_handler
from app.services.review_worker import review_handlers
from app.services.worker_dispatch import JobHandler, dispatch_one
from app.services.worker_presence import heartbeat, remove_heartbeat


async def _report_presence(engine: AsyncEngine, worker_id: UUID) -> None:
    logger = logging.getLogger(__name__)
    while True:
        try:
            await heartbeat(engine, worker_id)
        except Exception:
            logger.warning("worker presence update failed")
        await asyncio.sleep(5)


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
    worker_id = uuid4()
    owner = str(worker_id)
    logger = logging.getLogger(__name__)
    presence = asyncio.create_task(_report_presence(engine, worker_id)) if handlers else None
    try:
        while not stop.is_set():
            try:
                if "reconcile" in handlers:
                    await recover_abandoned_publication(create_session_factory(engine))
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
                    continue
    finally:
        if presence is not None:
            presence.cancel()
            await asyncio.gather(presence, return_exceptions=True)
            try:
                await remove_heartbeat(engine, worker_id)
            except Exception:
                logger.warning("worker presence cleanup failed")


async def run() -> None:
    """Run the local review worker with validated runtime dependencies."""

    settings = get_settings()
    configure_langsmith(settings)
    engine = create_engine(settings.database_url)
    try:
        factory = create_session_factory(engine)
        leases = JobLeaseService(factory)
        async with httpx.AsyncClient(trust_env=False) as client:
            handlers = dict(
                review_handlers(
                    settings, factory, leases, client, GroqModelProvider.from_settings(settings)
                )
            )
            if settings.enable_github_publish:
                handlers["publish"] = publication_handler(settings, leases, client)
            handlers["reconcile"] = reconciliation_handler(settings, leases, client)
            logging.getLogger(__name__).info("review worker started")
            await serve(engine, handlers, asyncio.Event())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    configure_logging()
    asyncio.run(run())
