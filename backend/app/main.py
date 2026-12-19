"""FastAPI application factory for the local-only service."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse

from app.api.cancellation import router as cancellation_router
from app.api.decisions import router as decisions_router
from app.api.events import router as events_router
from app.api.health import router as health_router
from app.api.reviews import router as reviews_router
from app.config import Settings, get_settings
from app.db.session import create_engine
from app.observability.langsmith import configure_langsmith
from app.observability.logging import configure_logging


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    app.state.database_engine = create_engine(app.state.settings.database_url)
    try:
        yield
    finally:
        await app.state.database_engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create the API with local-host and exact-origin protections."""

    selected_settings = settings or get_settings()
    configure_langsmith(selected_settings)
    app = FastAPI(title="PR Code Review Assistant", version="0.1.0", lifespan=lifespan)
    app.state.settings = selected_settings
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(selected_settings.allowed_hosts))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[selected_settings.frontend_origin],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "Last-Event-ID", "X-Idempotency-Key"],
    )

    @app.middleware("http")
    async def reject_untrusted_mutation_origin(request: Request, call_next: object) -> Response:
        is_mutation = request.method in {"POST", "PATCH", "PUT", "DELETE"}
        if is_mutation and request.url.path.startswith("/api"):
            origin = request.headers.get("origin")
            if origin is not None and origin != selected_settings.frontend_origin:
                return JSONResponse(status_code=403, content={"detail": "untrusted request origin"})
        return await call_next(request)  # type: ignore[operator, no-any-return]

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "invalid request"})

    app.include_router(health_router)
    app.include_router(events_router)
    app.include_router(cancellation_router)
    app.include_router(decisions_router)
    app.include_router(reviews_router)
    return app


app = create_app()
