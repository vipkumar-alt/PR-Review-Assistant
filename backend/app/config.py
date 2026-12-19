"""Typed, server-side configuration for the local application."""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings loaded from environment variables or the root ``.env`` file."""

    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    database_url: str
    checkpoint_database_url: str
    groq_api_key: SecretStr
    llm_model: str = Field(min_length=1)
    github_token: SecretStr | None = None
    enable_github_publish: bool = False
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str = Field(default="pr-review-assistant", min_length=1)
    langsmith_endpoint: str = "https://aws.api.smith.langchain.com"
    langsmith_agent_id: str | None = Field(default=None, min_length=1)
    langsmith_agent_environment: str | None = Field(
        default=None,
        pattern=r"^(local|development|staging|production)$",
    )
    langsmith_hide_inputs: bool = True
    langsmith_hide_outputs: bool = True
    frontend_origin: str
    vite_api_base_url: str
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1")

    max_changed_files: int = Field(default=30, ge=1)
    max_diff_lines: int = Field(default=3_000, ge=1)
    max_context_files: int = Field(default=20, ge=1)
    max_file_bytes: int = Field(default=100_000, ge=1)
    max_context_bytes: int = Field(default=500_000, ge=1)
    max_context_rounds: int = Field(default=3, ge=1)
    max_tool_calls: int = Field(default=100, ge=1)
    max_model_calls: int = Field(default=8, ge=1)
    max_input_tokens_per_call: int = Field(default=24_000, ge=1)
    max_total_tokens_per_review: int = Field(default=80_000, ge=1)
    model_context_tokens: int | None = Field(default=None, ge=1)
    review_timeout_seconds: int = Field(default=300, ge=1)

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, value: str | tuple[str, ...] | list[str]) -> tuple[str, ...]:
        if isinstance(value, tuple | list):
            return tuple(value)
        hosts = tuple(host.strip() for host in value.split(",") if host.strip())
        if not hosts:
            raise ValueError("ALLOWED_HOSTS must contain at least one host")
        return hosts

    @field_validator("frontend_origin", "vite_api_base_url")
    @classmethod
    def validate_local_http_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1"}:
            raise ValueError("must be an http URL bound to localhost or 127.0.0.1")
        if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
            raise ValueError("must be an origin without a path, query, or fragment")
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_capacity_relationships(self) -> Settings:
        if self.max_context_bytes < self.max_file_bytes:
            raise ValueError("MAX_CONTEXT_BYTES must be at least MAX_FILE_BYTES")
        if self.max_total_tokens_per_review < self.max_input_tokens_per_call:
            raise ValueError(
                "MAX_TOTAL_TOKENS_PER_REVIEW must be at least MAX_INPUT_TOKENS_PER_CALL"
            )
        if (
            self.model_context_tokens is not None
            and self.model_context_tokens <= self.max_input_tokens_per_call
        ):
            raise ValueError("MODEL_CONTEXT_TOKENS must leave capacity for model output")
        if self.enable_github_publish and not self.github_token:
            raise ValueError("GITHUB_TOKEN is required when ENABLE_GITHUB_PUBLISH is true")
        if self.langsmith_tracing and not self.langsmith_api_key:
            raise ValueError("LANGSMITH_API_KEY is required when LANGSMITH_TRACING is true")
        if self.langsmith_tracing:
            parsed = urlparse(self.langsmith_endpoint)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError("LANGSMITH_ENDPOINT must be an HTTPS URL")
            if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
                raise ValueError("LANGSMITH_ENDPOINT must not contain a path, query, or fragment")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the validated process configuration."""

    return Settings()  # type: ignore[call-arg]  # Values are loaded from environment variables.
