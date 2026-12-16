"""URL and HTTP trust-boundary tests; all GitHub responses are fake."""

from __future__ import annotations

import asyncio
import gzip

import httpx
import pytest
from pydantic import SecretStr

from app.services.github import (
    GitHubReadClient,
    GitHubReadError,
    InvalidPullRequestUrl,
    PullRequestIdentity,
    parse_pull_request_url,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", [None, True, 0, -1, "42"])
async def test_authenticated_user_requires_valid_numeric_id(account_id) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"id": account_id}))
    ) as client:
        with pytest.raises(GitHubReadError):
            await GitHubReadClient(client, token=SecretStr("fake")).get_authenticated_user_id()


@pytest.mark.asyncio
async def test_authenticated_user_uses_allowlisted_get_and_guard() -> None:
    calls = []

    async def fake(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={"id": 42})

    guarded = []

    async def guard():
        guarded.append(True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        assert (
            await GitHubReadClient(
                client, token=SecretStr("fake"), before_attempt=guard
            ).get_authenticated_user_id()
            == 42
        )
    assert calls == [("GET", "https://api.github.com/user")] and guarded == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "kind"),
    [
        (401, {}, "permission"),
        (403, {}, "permission"),
        (403, {"X-RateLimit-Remaining": "0"}, "rate_limited"),
        (403, {"Retry-After": "2"}, "rate_limited"),
        (429, {}, "rate_limited"),
        (404, {}, "not_found"),
        (503, {}, "transient"),
        (422, {}, "invalid_response"),
    ],
)
async def test_read_failures_are_classified_without_provider_body(
    status: int, headers: dict[str, str], kind: str
) -> None:
    calls = 0

    async def fake(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, headers=headers, text="sensitive-provider-content")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        with pytest.raises(GitHubReadError) as error:
            await GitHubReadClient(client).get_pull_request(PullRequestIdentity("owner", "repo", 1))
    assert error.value.kind == kind and error.value.status_code == status and calls == 1
    assert "sensitive-provider-content" not in str(error.value)


@pytest.mark.asyncio
async def test_transient_retry_is_bounded_and_each_attempt_is_guarded() -> None:
    calls = 0
    guards = 0

    async def fake(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503) if calls < 3 else httpx.Response(200, json={"number": 1})

    async def guard() -> None:
        nonlocal guards
        guards += 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        with pytest.raises(ValueError, match="guard"):
            GitHubReadClient(client, max_attempts=2)
        github = GitHubReadClient(client, max_attempts=3, before_attempt=guard)
        assert await github.get_pull_request(PullRequestIdentity("owner", "repo", 1)) == {
            "number": 1
        }
    assert calls == guards == 3


@pytest.mark.asyncio
async def test_retry_guard_stops_dispatch_and_permission_is_not_retried() -> None:
    calls = 0
    guards = 0

    async def fake(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    async def guard() -> None:
        nonlocal guards
        guards += 1
        if guards == 2:
            raise RuntimeError("budget exhausted")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        github = GitHubReadClient(client, max_attempts=3, before_attempt=guard)
        with pytest.raises(RuntimeError, match="budget exhausted"):
            await github.get_pull_request(PullRequestIdentity("owner", "repo", 1))
    assert calls == 1 and guards == 2

    calls = 0

    async def denied(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(403)

    async def allow() -> None:
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(denied)) as client:
        with pytest.raises(GitHubReadError) as error:
            await GitHubReadClient(client, max_attempts=3, before_attempt=allow).get_pull_request(
                PullRequestIdentity("owner", "repo", 1)
            )
    assert calls == 1 and error.value.kind == "permission"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "attempts", "kind"),
    [
        (503, 3, "transient"),
        (429, 1, "rate_limited"),
    ],
)
async def test_exhausted_transient_and_rate_limit_stop_at_bound(
    status: int, attempts: int, kind: str
) -> None:
    calls = 0

    async def fake(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status)

    async def allow() -> None:
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        with pytest.raises(GitHubReadError) as error:
            await GitHubReadClient(client, max_attempts=3, before_attempt=allow).get_pull_request(
                PullRequestIdentity("owner", "repo", 1)
            )
    assert calls == attempts and error.value.kind == kind


@pytest.mark.parametrize(
    ("url", "canonical"),
    [
        (
            "https://github.com/example/project/pull/123",
            "https://github.com/example/project/pull/123",
        ),
        (
            "https://github.com/Some-Org/repo.name_2/pull/1/",
            "https://github.com/Some-Org/repo.name_2/pull/1",
        ),
    ],
)
def test_valid_pull_request_url(url: str, canonical: str) -> None:
    assert parse_pull_request_url(url).canonical_url == canonical


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b/pull/1",
        "https://github.com.evil.test/a/b/pull/1",
        "https://github.com@evil.test/a/b/pull/1",
        "https://user@github.com/a/b/pull/1",
        "https://github.com:443/a/b/pull/1",
        "https://github.com/a/b/pull/1?x=y",
        "https://github.com/a/b/pull/1#section",
        "https://github.com/a/../pull/1",
        "https://github.com/a/%2e%2e/pull/1",
        "https://github.com/a/b/pull/0",
        "https://github.com/a/b/pull/01",
        "https://github.com/a/b/pull/1//",
        "https://github.com/-owner/b/pull/1",
        "https://github.com/a/b/pull/1\n",
        "https://github.com/a/b/pull/99999999999999999999999999999",
    ],
)
def test_reject_noncanonical_or_unsafe_urls(url: str) -> None:
    with pytest.raises(InvalidPullRequestUrl):
        parse_pull_request_url(url)


def test_direct_identity_construction_cannot_bypass_validation() -> None:
    with pytest.raises(InvalidPullRequestUrl):
        PullRequestIdentity("owner", "../secret", 1)


@pytest.mark.asyncio
async def test_api_url_is_constructed_and_token_stays_on_allowlisted_host() -> None:
    seen: list[httpx.Request] = []

    async def fake(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"number": 4})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        github = GitHubReadClient(client, token=SecretStr("example-token"))
        assert await github.get_pull_request(PullRequestIdentity("owner", "repo", 4)) == {
            "number": 4
        }
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert str(seen[0].url) == "https://api.github.com/repos/owner/repo/pulls/4"
    assert seen[0].headers["Authorization"] == "Bearer example-token"


@pytest.mark.asyncio
async def test_redirect_is_rejected_even_if_client_follows_redirects() -> None:
    requests: list[httpx.Request] = []

    async def fake(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.test/collect"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fake), follow_redirects=True
    ) as client:
        github = GitHubReadClient(client, token=SecretStr("example-token"))
        with pytest.raises(GitHubReadError, match="redirect rejected"):
            await github.get_pull_request(PullRequestIdentity("owner", "repo", 4))
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_total_request_timeout_is_enforced() -> None:
    async def stalled(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as client:
        github = GitHubReadClient(client, timeout_seconds=0.01)
        with pytest.raises(GitHubReadError, match="connection failed"):
            await github.get_pull_request(PullRequestIdentity("owner", "repo", 4))


@pytest.mark.asyncio
async def test_compare_rejects_untrusted_revision_before_network_call() -> None:
    async def no_call(_: httpx.Request) -> httpx.Response:
        pytest.fail("unsafe comparison must not make a request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_call)) as client:
        github = GitHubReadClient(client)
        with pytest.raises(ValueError):
            await github.compare_commits(
                PullRequestIdentity("owner", "repo", 4), "../bad", "b" * 40, fork_owner=None
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, content=b"x" * 20), "byte limit"),
        (httpx.Response(200, content=b"bad"), "invalid JSON"),
        (
            httpx.Response(
                200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(b"bad")
            ),
            "compressed",
        ),
        (httpx.Response(200, json=[]), "unexpected response"),
        (httpx.Response(403, text="sensitive provider body"), "read failed"),
    ],
)
async def test_response_limits_and_sanitized_errors(response: httpx.Response, message: str) -> None:
    async def fake(_: httpx.Request) -> httpx.Response:
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        github = GitHubReadClient(client, max_response_bytes=10)
        with pytest.raises(GitHubReadError, match=message) as error:
            await github.get_pull_request(PullRequestIdentity("owner", "repo", 4))
        assert "sensitive" not in str(error.value)
