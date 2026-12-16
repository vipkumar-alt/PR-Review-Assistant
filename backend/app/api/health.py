"""Liveness and readiness routes available before workflow features exist."""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from app.db.session import database_is_ready
from app.services.worker_presence import worker_available

router = APIRouter(prefix="/api/health", tags=["health"])


@router.get("/live")
async def live() -> dict[str, str]:
    """Report that the API process can serve requests."""

    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Report validated configuration and current PostgreSQL connectivity."""

    ready_now = await database_is_ready(request.app.state.database_engine)
    worker = "unknown"
    if ready_now:
        try:
            worker = (
                "available"
                if await worker_available(request.app.state.database_engine)
                else "unavailable"
            )
        except Exception:
            worker = "unknown"  # Do not expose database details in readiness responses.
    payload = {
        "status": "ok" if ready_now else "unavailable",
        "database": ready_now,
        "worker": worker,
    }
    return JSONResponse(
        status_code=status.HTTP_200_OK if ready_now else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload,
    )
