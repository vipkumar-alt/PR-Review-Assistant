"""Strict GitHub PR identity parsing and allowlisted read-only API access."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import SecretStr

_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z", re.ASCII)
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z", re.ASCII)
_PR_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?\Z",
    re.ASCII,
)
_MAX_PR_NUMBER = 2**63 - 1


class InvalidPullRequestUrl(ValueError):
    """A URL is not a supported canonical github.com pull request URL."""


GitHubFailureKind = Literal[
    "rate_limited", "permission", "not_found", "transient", "invalid_response"
]


class GitHubReadError(RuntimeError):
    """A GitHub read failed without exposing provider responses or credentials."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        kind: GitHubFailureKind = "invalid_response",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind


@dataclass(frozen=True, slots=True)
class PullRequestIdentity:
    """Validated repository identity, suitable for constructing API paths."""

    owner: str
    repo: str
    number: int

    def __post_init__(self) -> None:
        if (
            not _OWNER.fullmatch(self.owner)
            or "--" in self.owner
            or not _REPO.fullmatch(self.repo)
            or self.repo in {".", ".."}
            or isinstance(self.number, bool)
            or not isinstance(self.number, int)
            or not 1 <= self.number <= _MAX_PR_NUMBER
        ):
            raise InvalidPullRequestUrl("invalid GitHub pull request identity")

    @property
    def canonical_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


def parse_pull_request_url(value: str) -> PullRequestIdentity:
    """Parse a canonical public GitHub PR URL, normalizing one trailing slash."""

    match = _PR_URL.fullmatch(value)
    if match is None or len(match.group(3)) > 19:
        raise InvalidPullRequestUrl(
            "expected a canonical https://github.com/owner/repo/pull/number URL"
        )
    return PullRequestIdentity(match.group(1), match.group(2), int(match.group(3)))


class GitHubReadClient:
    """Construct a small allowlist of GET endpoints; never follow redirects."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        token: SecretStr | None = None,
        timeout_seconds: float = 15,
        max_response_bytes: int = 1_000_000,
        max_attempts: int = 1,
        before_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if timeout_seconds <= 0 or max_response_bytes <= 0 or not 1 <= max_attempts <= 3:
            raise ValueError("GitHub timeout and response limit must be positive")
        if max_attempts > 1 and before_attempt is None:
            raise ValueError("retries require a per-attempt cancellation and budget guard")
        self._client = client
        self._token = token
        self._timeout = timeout_seconds
        self._max_response_bytes = max_response_bytes
        self._max_attempts = max_attempts
        self._before_attempt = before_attempt

    async def get_pull_request(self, identity: PullRequestIdentity) -> dict[str, Any]:
        """Fetch metadata for a validated PR identity, with a bounded response."""

        url = (
            f"https://api.github.com/repos/{identity.owner}/{identity.repo}/pulls/{identity.number}"
        )
        return await self._get_json(url)

    async def get_authenticated_user_id(self) -> int:
        """Read the token's account ID; never accept a model- or browser-supplied author."""
        if self._token is None or not self._token.get_secret_value().strip():
            raise GitHubReadError("GitHub token is missing", kind="permission")
        data = await self._get_json("https://api.github.com/user")
        value = data.get("id")
        if type(value) is not int or not 1 <= value <= 2**63 - 1:
            raise GitHubReadError("GitHub returned invalid account metadata")
        return value

    async def compare_commits(
        self, identity: PullRequestIdentity, base_sha: str, head_sha: str, *, fork_owner: str | None
    ) -> dict[str, Any]:
        """Compare captured commit IDs, optionally in the fork owner's namespace."""

        if not re.fullmatch(r"[0-9a-f]{40}", base_sha) or not re.fullmatch(
            r"[0-9a-f]{40}", head_sha
        ):
            raise ValueError("comparison revisions must be full lowercase commit SHAs")
        if fork_owner is not None and (not _OWNER.fullmatch(fork_owner) or "--" in fork_owner):
            raise ValueError("invalid fork owner")
        head = f"{fork_owner}:{head_sha}" if fork_owner is not None else head_sha
        url = f"https://api.github.com/repos/{identity.owner}/{identity.repo}/compare/{base_sha}...{head}"
        return await self._get_json(url, params={"per_page": "1"})

    async def _get_json(self, url: str, *, params: dict[str, str] | None = None) -> dict[str, Any]:
        data, _ = await self._get_json_response(url, params=params)
        if not isinstance(data, dict):
            raise GitHubReadError("GitHub returned an unexpected response")
        return data

    async def list_pull_request_files(
        self, identity: PullRequestIdentity, *, page: int, per_page: int
    ) -> tuple[list[Any], bool]:
        """Fetch one constructed files page, never following returned link URLs."""

        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 3001:
            raise ValueError("invalid page")
        if isinstance(per_page, bool) or not isinstance(per_page, int) or not 1 <= per_page <= 100:
            raise ValueError("invalid page size")
        url = f"https://api.github.com/repos/{identity.owner}/{identity.repo}/pulls/{identity.number}/files"
        data, has_next = await self._get_json_response(
            url, params={"page": str(page), "per_page": str(per_page)}
        )
        if not isinstance(data, list):
            raise GitHubReadError("GitHub returned an unexpected files response")
        return data, has_next

    async def list_pull_request_reviews(
        self, identity: PullRequestIdentity, *, page: int, per_page: int
    ) -> tuple[list[Any], bool]:
        """Read one reconstructed review page without following returned links."""
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 100:
            raise ValueError("invalid page")
        if isinstance(per_page, bool) or not isinstance(per_page, int) or not 1 <= per_page <= 100:
            raise ValueError("invalid page size")
        url = f"https://api.github.com/repos/{identity.owner}/{identity.repo}/pulls/{identity.number}/reviews"
        data, has_next = await self._get_json_response(
            url, params={"page": str(page), "per_page": str(per_page)}
        )
        if not isinstance(data, list) or len(data) > per_page:
            raise GitHubReadError("GitHub returned an unexpected reviews response")
        return data, has_next

    async def get_git_object(
        self, identity: PullRequestIdentity, *, kind: str, sha: str
    ) -> dict[str, Any]:
        """Fetch an allowlisted Git object by a full SHA, with no redirects."""
        if kind not in {"commits", "trees", "blobs"} or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("invalid Git object kind or SHA")
        url = f"https://api.github.com/repos/{identity.owner}/{identity.repo}/git/{kind}/{sha}"
        return await self._get_json(url)

    async def _get_json_response(
        self, url: str, *, params: dict[str, str] | None = None
    ) -> tuple[Any, bool]:
        for attempt in range(self._max_attempts):
            if self._before_attempt is not None:
                await self._before_attempt()
            try:
                return await self._get_json_once(url, params=params)
            except GitHubReadError as exc:
                if exc.kind != "transient" or attempt + 1 == self._max_attempts:
                    raise
                await asyncio.sleep(0.05 * (2**attempt))
        raise AssertionError("unreachable")

    async def _get_json_once(
        self, url: str, *, params: dict[str, str] | None = None
    ) -> tuple[Any, bool]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Accept-Encoding": "identity",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token is not None and self._token.get_secret_value():
            headers["Authorization"] = f"Bearer {self._token.get_secret_value()}"
        try:
            async with asyncio.timeout(self._timeout):
                async with self._client.stream(
                    "GET",
                    url,
                    headers=headers,
                    params=params,
                    follow_redirects=False,
                    timeout=self._timeout,
                ) as response:
                    if 300 <= response.status_code < 400:
                        raise GitHubReadError(
                            "GitHub redirect rejected", status_code=response.status_code
                        )
                    if response.status_code != 200:
                        status = response.status_code
                        if status == 429 or (
                            status == 403
                            and (
                                response.headers.get("X-RateLimit-Remaining") == "0"
                                or "Retry-After" in response.headers
                            )
                        ):
                            kind: GitHubFailureKind = "rate_limited"
                        elif status in {401, 403}:
                            kind = "permission"
                        elif status == 404:
                            kind = "not_found"
                        elif status in {408, 500, 502, 503, 504}:
                            kind = "transient"
                        else:
                            kind = "invalid_response"
                        raise GitHubReadError("GitHub read failed", status_code=status, kind=kind)
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise GitHubReadError("GitHub compressed response rejected")
                    # Only the presence of a next relation is used. The next
                    # request is always reconstructed from validated identity.
                    has_next = "next" in response.links
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > self._max_response_bytes:
                            raise GitHubReadError("GitHub response exceeds configured byte limit")
                        content.extend(chunk)
        except (httpx.HTTPError, TimeoutError):
            raise GitHubReadError("GitHub connection failed", kind="transient") from None
        try:
            data = json.loads(content)
        except (ValueError, UnicodeDecodeError):
            raise GitHubReadError("GitHub returned invalid JSON") from None
        return data, has_next
