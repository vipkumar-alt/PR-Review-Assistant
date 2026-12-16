"""Test-only subprocess: terminate after a resume checkpoint, before reconciliation."""

import asyncio
import os
import sys

import httpx

from app.config import Settings
from app.db.session import create_engine, create_session_factory
from app.integrations.fakes import ScriptedModelProvider
from app.services.graph_jobs import GraphJobHandler
from app.services.job_leases import JobLeaseService
from app.services.review_worker import review_handlers
from app.services.worker_dispatch import dispatch_one


async def main() -> None:
    url = sys.argv[1]
    settings = Settings(
        _env_file=None,
        database_url=url.replace("postgresql://", "postgresql+psycopg://", 1),
        checkpoint_database_url=url,
        groq_api_key="test-key",
        llm_model="fake",
        frontend_origin="http://localhost:5173",
        vite_api_base_url="http://localhost:8000",
        github_token=None,
        enable_github_publish=False,
        model_context_tokens=128000,
    )
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)

    async def crash(*args, **kwargs):
        os._exit(23)

    async def forbidden(request):
        raise AssertionError("resume must not call GitHub")

    GraphJobHandler._reconcile = crash
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        handlers = review_handlers(settings, factory, leases, client, ScriptedModelProvider([]))
        await dispatch_one(
            engine,
            leases,
            {"resume": handlers["resume"]},
            owner="crash-subprocess",
            lease_seconds=30,
            heartbeat_seconds=1,
        )
    await engine.dispose()
    raise AssertionError("resume did not reach crash point")


if __name__ == "__main__":
    asyncio.run(main())
