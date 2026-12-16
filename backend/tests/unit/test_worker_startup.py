"""Worker startup registers review handlers only with valid budget settings."""

from unittest.mock import AsyncMock

import pytest

from app import worker


@pytest.mark.asyncio
async def test_worker_registers_review_handlers(settings, monkeypatch) -> None:
    settings = settings.model_copy(update={"model_context_tokens": 128000})
    engine = type("Engine", (), {"dispose": AsyncMock()})()
    served = []

    async def serve(actual_engine, handlers, stop):
        served.append((actual_engine, set(handlers)))

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "create_engine", lambda url: engine)
    monkeypatch.setattr(worker, "create_session_factory", lambda actual_engine: object())
    monkeypatch.setattr(worker.GroqModelProvider, "from_settings", lambda settings: object())
    monkeypatch.setattr(worker, "serve", serve)
    await worker.run()
    assert served == [(engine, {"start", "resume", "reconcile"})]
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_rejects_missing_model_capacity_before_serving(settings, monkeypatch) -> None:
    engine = type("Engine", (), {"dispose": AsyncMock()})()
    serve = AsyncMock()
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "create_engine", lambda url: engine)
    monkeypatch.setattr(worker, "create_session_factory", lambda actual_engine: object())
    monkeypatch.setattr(worker.GroqModelProvider, "from_settings", lambda settings: object())
    monkeypatch.setattr(worker, "serve", serve)
    with pytest.raises(ValueError, match="MODEL_CONTEXT_TOKENS"):
        await worker.run()
    serve.assert_not_awaited()
    engine.dispose.assert_awaited_once()
