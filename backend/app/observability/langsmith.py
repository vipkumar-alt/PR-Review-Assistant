"""Opt-in LangSmith configuration for LangChain model runs."""

from __future__ import annotations

import os

from app.config import Settings

LANGSMITH_ROOT_RUN_NAME = "PR Review Assistant"


def configure_langsmith(settings: Settings) -> bool:
    """Configure process-wide LangSmith tracing and return whether it is enabled."""

    if not settings.langsmith_tracing:
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ.pop("LANGSMITH_AGENT_ID", None)
        os.environ.pop("LANGSMITH_AGENT_ENVIRONMENT", None)
        os.environ.pop("LANGSMITH_PROJECT", None)
        os.environ.pop("LANGCHAIN_PROJECT", None)
        os.environ.pop("LANGCHAIN_SESSION", None)
        return False

    if settings.langsmith_api_key is None:
        raise ValueError("LANGSMITH_API_KEY is required when LANGSMITH_TRACING is true")

    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key.get_secret_value()
    os.environ["LANGSMITH_ENDPOINT"] = settings.langsmith_endpoint
    os.environ["LANGSMITH_HIDE_INPUTS"] = str(settings.langsmith_hide_inputs).lower()
    os.environ["LANGSMITH_HIDE_OUTPUTS"] = str(settings.langsmith_hide_outputs).lower()
    if settings.langsmith_agent_id and settings.langsmith_agent_environment:
        os.environ["LANGSMITH_AGENT_ID"] = settings.langsmith_agent_id
        os.environ["LANGSMITH_AGENT_ENVIRONMENT"] = settings.langsmith_agent_environment
        os.environ.pop("LANGSMITH_PROJECT", None)
        os.environ.pop("LANGCHAIN_PROJECT", None)
        os.environ.pop("LANGCHAIN_SESSION", None)
    else:
        os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
        os.environ.pop("LANGSMITH_AGENT_ID", None)
        os.environ.pop("LANGSMITH_AGENT_ENVIRONMENT", None)
    return True
