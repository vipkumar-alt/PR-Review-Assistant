"""Fake HTTP tests for the inert single-attempt publication transport."""

import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.integrations.github_publication import CommentPayload, submit_comment_once
from app.services.github import PullRequestIdentity

IDENTITY = PullRequestIdentity("owner", "repo", 7)
TOKEN = SecretStr("fake-token")
PAYLOAD = {
    "commit_id": "a" * 40,
    "event": "COMMENT",
    "body": "review marker",
    "comments": [{"path": "src/main.py", "line": 3, "side": "RIGHT", "body": "issue"}],
}
VALID = {
    "id": 123,
    "user": {"id": 42},
    "state": "COMMENTED",
    "commit_id": "a" * 40,
    "body": "review marker",
    "html_url": "https://github.com/owner/repo/pull/7#pullrequestreview-123",
}


@pytest.mark.parametrize(
    "change",
    [
        {"event": "APPROVE"},
        {"commit_id": "bad"},
        {"comments": [{"path": "../secret", "line": 1, "side": "RIGHT", "body": "x"}]},
        {"comments": [{"path": "x.py", "line": 1, "side": "LEFT", "body": "x"}]},
    ],
)
def test_payload_rejects_unsupported_content(change) -> None:
    with pytest.raises(ValidationError):
        CommentPayload.model_validate({**PAYLOAD, **change})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "accepted",
        "timeout",
        "server_error",
        "rejected",
        "redirect",
        "wrong_author",
        "wrong_commit",
        "wrong_body",
        "wrong_url",
        "invalid_json",
        "oversized",
    ],
)
async def test_exactly_one_attempt_and_uncertain_responses(case) -> None:
    seen = []

    def fake(request):
        seen.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://api.github.com/repos/owner/repo/pulls/7/reviews"
        assert request.headers["authorization"] == "Bearer fake-token"
        assert json.loads(request.content) == PAYLOAD
        if case == "timeout":
            raise httpx.ReadTimeout("fake transport error")
        if case == "server_error":
            return httpx.Response(500)
        if case == "rejected":
            return httpx.Response(403)
        if case == "redirect":
            return httpx.Response(302, headers={"location": "https://evil.example"})
        if case == "invalid_json":
            return httpx.Response(201, content=b"not json")
        if case == "oversized":
            return httpx.Response(201, content=b"x" * 1000)
        data = dict(VALID)
        if case == "wrong_author":
            data["user"] = {"id": 43}
        elif case == "wrong_commit":
            data["commit_id"] = "b" * 40
        elif case == "wrong_body":
            data["body"] = "different"
        elif case == "wrong_url":
            data["html_url"] = "https://evil.example/review"
        return httpx.Response(201, json=data)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fake), follow_redirects=True
    ) as client:
        result = await submit_comment_once(
            client,
            identity=IDENTITY,
            token=TOKEN,
            payload=CommentPayload.model_validate(PAYLOAD),
            expected_author_id=42,
            max_response_bytes=500,
        )
    assert len(seen) == 1
    assert result.status == (
        "accepted" if case == "accepted" else "rejected" if case == "rejected" else "unknown"
    )
    if case == "accepted":
        assert result.review_id == 123 and result.review_url == VALID["html_url"]
