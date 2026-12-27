"""Single-attempt GitHub COMMENT transport; not registered with the worker."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from app.services.changed_files import _validate_relative_path
from app.services.github import PullRequestIdentity


class InlineComment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    path: str = Field(min_length=1, max_length=4096)
    line: int = Field(ge=1, le=2**31 - 1)
    side: Literal["RIGHT"]
    body: str = Field(min_length=1, max_length=65536, repr=False)
    start_line: int | None = Field(default=None, ge=1, le=2**31 - 1)
    start_side: Literal["RIGHT"] | None = None

    @field_validator("path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        return _validate_relative_path(value)

    @model_validator(mode="after")
    def valid_range(self) -> InlineComment:
        if (self.start_line is None) != (self.start_side is None) or (
            self.start_line is not None and self.start_line >= self.line
        ):
            raise ValueError("invalid inline range")
        return self


class CommentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    commit_id: str = Field(pattern=r"^[0-9a-f]{40}$")
    event: Literal["COMMENT"]
    body: str = Field(min_length=1, max_length=65536, repr=False)
    comments: list[InlineComment] = Field(max_length=100, repr=False)

    @model_validator(mode="after")
    def byte_limits(self) -> CommentPayload:
        if len(self.body.encode()) > 65536 or any(
            len(item.body.encode()) > 65536 for item in self.comments
        ):
            raise ValueError("review text exceeds byte limit")
        return self


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    status: Literal["accepted", "rejected", "unknown"]
    review_id: int | None = None
    review_url: str | None = None
    reason: str | None = None


async def submit_comment_once(
    client: httpx.AsyncClient,
    *,
    identity: PullRequestIdentity,
    token: SecretStr,
    payload: CommentPayload,
    expected_author_id: int,
    timeout_seconds: float = 15,
    max_response_bytes: int = 1_000_000,
) -> SubmissionResult:
    """Submit one bounded request; uncertain responses must be reconciled, never retried.

    The caller must first verify the frozen payload, snapshot, permission,
    cancellation and lease, and durably record the possible dispatch. This
    transport is intentionally not wired into an API or worker.
    """
    if (
        not token.get_secret_value().strip()
        or type(expected_author_id) is not int
        or expected_author_id < 1
        or timeout_seconds <= 0
        or max_response_bytes <= 0
    ):
        raise ValueError("invalid publication transport configuration")
    url = f"https://api.github.com/repos/{identity.owner}/{identity.repo}/pulls/{identity.number}/reviews"
    headers = {
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "identity",
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": f"Bearer {token.get_secret_value()}",
    }
    try:
        async with asyncio.timeout(timeout_seconds):
            async with client.stream(
                "POST",
                url,
                headers=headers,
                json=payload.model_dump(exclude_none=True),
                follow_redirects=False,
                timeout=timeout_seconds,
            ) as response:
                if response.status_code in {400, 401, 403, 404, 405, 410, 422, 429}:
                    reasons = {
                        400: "github_rejected_bad_request",
                        401: "github_rejected_authentication",
                        403: "github_rejected_permission",
                        404: "github_rejected_not_found",
                        405: "github_rejected_method",
                        410: "github_rejected_gone",
                        422: "github_rejected_validation",
                        429: "github_rejected_rate_limited",
                    }
                    return SubmissionResult("rejected", reason=reasons[response.status_code])
                if response.status_code != 200 and response.status_code != 201:
                    return SubmissionResult("unknown", reason="delivery_unknown")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    return SubmissionResult("unknown", reason="invalid_response")
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > max_response_bytes:
                        return SubmissionResult("unknown", reason="invalid_response")
                    raw.extend(chunk)
        data = json.loads(raw)
        if not isinstance(data, dict):
            return SubmissionResult("unknown", reason="invalid_response")
        review_id = data.get("id")
        author = data.get("user")
        review_url = data.get("html_url")
        if (
            type(review_id) is not int
            or review_id < 1
            or not isinstance(author, dict)
            or type(author.get("id")) is not int
            or author["id"] != expected_author_id
            or data.get("state") != "COMMENTED"
            or data.get("commit_id") != payload.commit_id
            or data.get("body") != payload.body
            or not isinstance(review_url, str)
        ):
            return SubmissionResult("unknown", reason="invalid_response")
        parsed = urlparse(review_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.path.casefold()
            != f"/{identity.owner}/{identity.repo}/pull/{identity.number}".casefold()
            or parsed.fragment != f"pullrequestreview-{review_id}"
        ):
            return SubmissionResult("unknown", reason="invalid_response")
        return SubmissionResult("accepted", review_id, review_url)
    except (httpx.HTTPError, TimeoutError, ValueError, UnicodeDecodeError):
        return SubmissionResult("unknown", reason="delivery_unknown")
