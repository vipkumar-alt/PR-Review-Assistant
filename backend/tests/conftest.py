from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.config import Settings

# Tests must never consume credentials or limits from the developer's shell or
# .env. Integration tests select their database separately via TEST_DATABASE_URL.
for name in list(os.environ):
    if name.lower() in Settings.model_fields:
        os.environ.pop(name, None)
Settings.model_config["env_file"] = None

os.environ.update(
    {
        "DATABASE_URL": "postgresql+psycopg://reviewer:reviewer@127.0.0.1:5433/pr_reviewer_test",
        "CHECKPOINT_DATABASE_URL": "postgresql://reviewer:reviewer@127.0.0.1:5433/pr_reviewer_test",
        "GROQ_API_KEY": "test-key",
        "LLM_MODEL": "fake-model",
        "FRONTEND_ORIGIN": "http://localhost:5173",
        "VITE_API_BASE_URL": "http://127.0.0.1:8000",
    }
)

from app.main import create_app  # noqa: E402  # Settings must be isolated before app creation.


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="postgresql+psycopg://reviewer:reviewer@127.0.0.1:5433/pr_reviewer_test",
        checkpoint_database_url="postgresql://reviewer:reviewer@127.0.0.1:5433/pr_reviewer_test",
        groq_api_key="test-key",
        llm_model="fake-model",
        frontend_origin="http://localhost:5173",
        vite_api_base_url="http://127.0.0.1:8000",
        allowed_hosts=("localhost", "127.0.0.1", "testserver"),
    )


@pytest.fixture
def client(settings: Settings) -> TestClient:
    with TestClient(create_app(settings)) as test_client:
        yield test_client
