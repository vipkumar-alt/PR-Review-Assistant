"""Fake GitHub responses never turn uncertainty into a blind retry."""

import httpx
import pytest

from app.services.github import GitHubReadClient, PullRequestIdentity
from app.services.publication_reconciliation import find_published_review

IDENTITY = PullRequestIdentity("owner", "repo", 7)
COMMIT = "a" * 40
MARKER = "<!-- pr-review-assistant:review:decision -->"
BODY = f"Review text\n\n{MARKER}"


def review(review_id=123, *, author=42, commit=COMMIT, body=BODY, state="COMMENTED", url=None):
    return {
        "id": review_id,
        "user": {"id": author},
        "commit_id": commit,
        "body": body,
        "state": state,
        "html_url": url or f"https://github.com/owner/repo/pull/7#pullrequestreview-{review_id}",
    }


async def reconcile(pages, *, max_pages=3):
    requests = []
    guards = []

    async def fake(request):
        assert request.method == "GET" and request.url.host == "api.github.com"
        assert request.url.path == "/repos/owner/repo/pulls/7/reviews"
        page = int(request.url.params["page"])
        requests.append(page)
        entries, next_page = pages[page - 1]
        headers = {"Link": '<https://evil.test/steal>; rel="next"'} if next_page else {}
        return httpx.Response(200, json=entries, headers=headers)

    async def guard():
        guards.append(True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        result = await find_published_review(
            GitHubReadClient(client, before_attempt=guard),
            IDENTITY,
            expected_author_id=42,
            expected_commit=COMMIT,
            marker=MARKER,
            expected_body=BODY,
            max_pages=max_pages,
        )
    return result, requests, guards


@pytest.mark.asyncio
async def test_exact_match_requires_complete_pagination_and_guarded_reads() -> None:
    result, requests, guards = await reconcile(
        [([review(122, author=77)], True), ([review()], False)]
    )
    assert result.status == "matched" and result.review_id == 123
    assert result.review_url == "https://github.com/owner/repo/pull/7#pullrequestreview-123"
    assert requests == [1, 2] and len(guards) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate",
    [
        review(author=99),
        review(commit="b" * 40),
        review(body="other"),
        review(state="PENDING"),
        review(url="https://evil.test/pull/7"),
    ],
)
async def test_untrusted_or_nonmatching_review_is_never_accepted(candidate) -> None:
    result, _, _ = await reconcile([([candidate], False)])
    assert result.status == "unresolved" and result.review_id is None


@pytest.mark.asyncio
async def test_duplicate_matches_and_incomplete_listing_never_confirm() -> None:
    result, _, _ = await reconcile([([review(1), review(2)], False)])
    assert result.status == "ambiguous" and result.review_id is None
    result, _, _ = await reconcile([([review()], True)], max_pages=1)
    assert result.status == "unresolved" and result.review_id is None
    result, _, _ = await reconcile([([], False)])
    assert result.status == "unresolved"
