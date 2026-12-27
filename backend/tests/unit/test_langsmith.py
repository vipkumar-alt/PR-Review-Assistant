from __future__ import annotations

import os

import pytest

from app.config import Settings
from app.observability.langsmith import LANGSMITH_ROOT_RUN_NAME, configure_langsmith


def valid_values() -> dict[str, str]:
    return {
        "database_url": "postgresql+psycopg://reviewer:reviewer@127.0.0.1:5432/pr_reviewer",
        "checkpoint_database_url": "postgresql://reviewer:reviewer@127.0.0.1:5432/pr_reviewer",
        "groq_api_key": "test-groq-key",
        "llm_model": "fake-model",
        "frontend_origin": "http://127.0.0.1:5173",
        "vite_api_base_url": "http://127.0.0.1:8000",
    }


def test_langsmith_disabled_clears_process_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "old-key")
    settings = Settings(**valid_values(), langsmith_tracing=False)

    assert configure_langsmith(settings) is False
    assert os.environ["LANGSMITH_TRACING"] == "false"


def test_langsmith_enabled_configures_privacy_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGSMITH_API_KEY", "original-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "original-project")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
    monkeypatch.setenv("LANGSMITH_HIDE_INPUTS", "true")
    monkeypatch.setenv("LANGSMITH_HIDE_OUTPUTS", "true")
    settings = Settings(
        **valid_values(),
        langsmith_tracing=True,
        langsmith_api_key="test-langsmith-key",
        langsmith_project="pr-review-tests",
        langsmith_endpoint="https://aws.api.smith.langchain.com",
        langsmith_agent_id="pr-code-reviewer",
        langsmith_agent_environment="local",
    )

    assert configure_langsmith(settings) is True
    assert os.environ["LANGSMITH_TRACING"] == "true"
    assert os.environ["LANGSMITH_API_KEY"] == "test-langsmith-key"
    assert os.environ["LANGSMITH_ENDPOINT"] == "https://aws.api.smith.langchain.com"
    assert os.environ["LANGSMITH_AGENT_ID"] == "pr-code-reviewer"
    assert os.environ["LANGSMITH_AGENT_ENVIRONMENT"] == "local"
    assert "LANGSMITH_PROJECT" not in os.environ
    assert "LANGCHAIN_PROJECT" not in os.environ
    assert "LANGCHAIN_SESSION" not in os.environ


def test_pr_review_assistant_root_run_name() -> None:
    assert LANGSMITH_ROOT_RUN_NAME == "PR Review Assistant"
