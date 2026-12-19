from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def valid_values() -> dict[str, str]:
    return {
        "database_url": "postgresql+psycopg://reviewer:reviewer@127.0.0.1:5432/pr_reviewer",
        "checkpoint_database_url": "postgresql://reviewer:reviewer@127.0.0.1:5432/pr_reviewer",
        "groq_api_key": "test-key",
        "llm_model": "fake-model",
        "frontend_origin": "http://localhost:5173",
        "vite_api_base_url": "http://127.0.0.1:8000",
    }


def test_publishing_is_disabled_by_default() -> None:
    assert Settings(**valid_values()).enable_github_publish is False


def test_langsmith_tracing_is_disabled_by_default() -> None:
    settings = Settings(**valid_values())
    assert settings.langsmith_tracing is False
    assert settings.langsmith_api_key is None
    assert settings.langsmith_hide_inputs is True
    assert settings.langsmith_hide_outputs is True


def test_langsmith_tracing_requires_an_api_key() -> None:
    with pytest.raises(ValidationError, match="LANGSMITH_API_KEY"):
        Settings(**valid_values(), langsmith_tracing=True)


def test_langsmith_tracing_accepts_explicit_configuration() -> None:
    settings = Settings(
        **valid_values(),
        langsmith_tracing=True,
        langsmith_api_key="test-langsmith-key",
        langsmith_project="pr-review-tests",
        langsmith_endpoint="https://aws.api.smith.langchain.com",
        langsmith_agent_id="pr-code-reviewer",
        langsmith_agent_environment="local",
    )
    assert settings.langsmith_endpoint == "https://aws.api.smith.langchain.com"
    assert settings.langsmith_agent_id == "pr-code-reviewer"
    assert settings.langsmith_agent_environment == "local"


def test_standard_fixture_does_not_read_developer_credentials(settings: Settings) -> None:
    assert settings.github_token is None
    assert settings.model_context_tokens is None
    assert settings.groq_api_key.get_secret_value() == "test-key"
    assert settings.max_tool_calls == 100


def test_publishing_requires_a_github_token() -> None:
    with pytest.raises(ValidationError, match="GITHUB_TOKEN"):
        Settings(**valid_values(), enable_github_publish=True)


def test_total_budget_must_cover_one_model_input() -> None:
    with pytest.raises(ValidationError, match="MAX_TOTAL_TOKENS_PER_REVIEW"):
        Settings(**valid_values(), max_total_tokens_per_review=1)


def test_configured_model_capacity_must_leave_room_for_output() -> None:
    with pytest.raises(ValidationError, match="MODEL_CONTEXT_TOKENS"):
        Settings(**valid_values(), model_context_tokens=24_000)
    assert Settings(**valid_values(), model_context_tokens=32_000).model_context_tokens == 32_000


def test_remote_frontend_origin_is_rejected() -> None:
    values = valid_values()
    values["frontend_origin"] = "https://example.com"
    with pytest.raises(ValidationError, match="localhost"):
        Settings(**values)
