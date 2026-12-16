"""Bounded, read-only matching of an uncertain GitHub review."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.events import append_event
from app.db.models import Decision, Job, PublicationAttempt, Review
from app.services.github import (
    GitHubReadClient,
    GitHubReadError,
    PullRequestIdentity,
    parse_pull_request_url,
)
from app.services.job_leases import JobLease, JobLeaseService
from app.services.snapshots import PullRequestSnapshot
from app.services.worker_dispatch import JobHandler, RetryReconciliation

_RETRY_DELAYS_SECONDS = (30, 120)


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    status: Literal["matched", "unresolved", "ambiguous"]
    review_id: int | None = None
    review_url: str | None = None


class ReconciliationConflict(ValueError):
    """The frozen publication records are inconsistent."""


class ReconciliationReadLimit(Exception):
    """The durable reconciliation read allowance is exhausted."""


@dataclass(frozen=True, slots=True)
class _ExpectedReview:
    identity: PullRequestIdentity
    author_id: int
    commit: str
    marker: str
    body: str
    payload_hash: str


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


async def _load_expected(
    session: AsyncSession, lease: JobLease, intent_id: UUID
) -> tuple[Review, PublicationAttempt, _ExpectedReview]:
    review = await session.get(Review, lease.review_id)
    job = await session.get(Job, lease.job_id)
    attempt = await session.get(PublicationAttempt, intent_id)
    if (
        review is None
        or job is None
        or lease.kind not in {"publish", "reconcile"}
        or job.kind != lease.kind
        or attempt is None
        or attempt.review_id != review.id
        or job.action_key
        != (
            f"decision:{attempt.decision_id}"
            if lease.kind == "publish"
            else f"reconcile:{attempt.id}"
        )
        or attempt.request_started_at is None
        or type(attempt.github_author_id) is not int
        or attempt.github_author_id < 1
    ):
        raise ReconciliationConflict("publication attempt is unavailable")
    decision = await session.get(Decision, attempt.decision_id)
    if decision is None or decision.review_id != review.id or decision.action != "publish":
        raise ReconciliationConflict("publication decision is unavailable")
    try:
        snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
        identity = parse_pull_request_url(review.pr_url)
        expected_snapshot = {
            "repo_identity": review.repo_identity,
            "pull_number": snapshot.pull_number,
            "base_sha": snapshot.base_sha,
            "merge_base_sha": snapshot.merge_base_sha,
            "head_sha": snapshot.head_sha,
        }
        frozen = decision.frozen_content
        payload = frozen["payload"]
        marker = f"<!-- pr-review-assistant:{review.id}:{decision.id} -->"
        confirmation = {
            "review_id": str(review.id),
            "preview_id": str(decision.id),
            "draft_revision": decision.draft_revision,
            "finding_ids": frozen["selected_ids"],
            "snapshot": expected_snapshot,
            "payload_sha256": decision.payload_hash,
        }
        if (
            decision.snapshot != expected_snapshot
            or review.pr_number != snapshot.pull_number
            or review.repo_identity
            != f"{snapshot.base_repository.owner}/{snapshot.base_repository.name}"
            or (review.base_sha, review.merge_base_sha, review.head_sha)
            != (snapshot.base_sha, snapshot.merge_base_sha, snapshot.head_sha)
            or (identity.owner.casefold(), identity.repo.casefold(), identity.number)
            != (
                snapshot.base_repository.owner.casefold(),
                snapshot.base_repository.name.casefold(),
                snapshot.pull_number,
            )
            or not isinstance(payload, dict)
            or payload.get("event") != "COMMENT"
            or payload.get("commit_id") != snapshot.head_sha
            or not isinstance(payload.get("body"), str)
            or payload["body"].count(marker) != 1
            or attempt.marker != marker
            or not hmac.compare_digest(_digest(payload), decision.payload_hash)
            or not hmac.compare_digest(attempt.payload_hash, decision.payload_hash)
            or not hmac.compare_digest(_digest(confirmation), frozen["confirmation_sha256"])
        ):
            raise ReconciliationConflict("frozen publication changed")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ReconciliationConflict):
            raise
        raise ReconciliationConflict("invalid frozen publication") from None
    return (
        review,
        attempt,
        _ExpectedReview(
            identity,
            attempt.github_author_id,
            snapshot.head_sha,
            marker,
            payload["body"],
            attempt.payload_hash,
        ),
    )


async def reconcile_unknown_publication(
    settings: Settings,
    leases: JobLeaseService,
    lease: JobLease,
    intent_id: UUID,
    http_client: httpx.AsyncClient,
) -> ReconciliationResult:
    """Resolve an uncertain send by exact read-only matching under a valid lease.

    Cancellation does not prevent reads: an already-sent review may still exist.
    Each HTTP attempt consumes a separate durable allowance before dispatch.
    """
    async with leases.fenced_transaction(lease) as session:
        review, attempt, expected = await _load_expected(session, lease, intent_id)
        if attempt.status == "published" and review.publication_status == "published":
            if (
                attempt.github_review_id is None
                or attempt.github_url is None
                or not attempt.github_review_id.isdecimal()
            ):
                raise ReconciliationConflict("invalid published result")
            return ReconciliationResult(
                "matched", int(attempt.github_review_id), attempt.github_url
            )
        if attempt.status != "unknown" or review.publication_status != "unknown":
            raise ReconciliationConflict("publication is not unknown")

    async def reserve_read() -> None:
        async with leases.fenced_transaction(lease) as session:
            review, attempt, current = await _load_expected(session, lease, intent_id)
            if (
                attempt.status != "unknown"
                or review.publication_status != "unknown"
                or current != expected
            ):
                raise ReconciliationConflict("publication changed during reconciliation")
            usage = dict(review.usage or {})
            count = usage.get("publication_reconciliation_reads", 0)
            if type(count) is not int or count < 0:
                raise ReconciliationConflict("invalid reconciliation allowance")
            if count >= settings.max_tool_calls:
                raise ReconciliationReadLimit
            usage["publication_reconciliation_reads"] = count + 1
            review.usage = usage

    github = GitHubReadClient(http_client, token=settings.github_token, before_attempt=reserve_read)
    try:
        async with asyncio.timeout(30):
            result = await find_published_review(
                github,
                expected.identity,
                expected_author_id=expected.author_id,
                expected_commit=expected.commit,
                marker=expected.marker,
                expected_body=expected.body,
            )
    except (TimeoutError, ReconciliationReadLimit):
        return ReconciliationResult("unresolved")
    if result.status != "matched":
        return result
    async with leases.fenced_transaction(lease) as session:
        review, attempt, current = await _load_expected(session, lease, intent_id)
        if (
            attempt.status != "unknown"
            or review.publication_status != "unknown"
            or current != expected
        ):
            raise ReconciliationConflict("publication changed during reconciliation")
        attempt.status = "published"
        attempt.github_review_id = str(result.review_id)
        attempt.github_url = result.review_url
        attempt.error = None
        review.publication_status = "published"
        await append_event(
            session,
            review_id=review.id,
            event_type="publication_published",
            stage="published",
            payload={"github_review_id": result.review_id, "github_url": result.review_url},
        )
    return result


def reconciliation_handler(
    settings: Settings, leases: JobLeaseService, http_client: httpx.AsyncClient
) -> JobHandler:
    """Build the worker handler for already-unknown attempts; never sends a review."""

    async def handle(lease: JobLease) -> None:
        async with leases.fenced_transaction(lease) as session:
            job = await session.get(Job, lease.job_id)
            if job is None or lease.kind != "reconcile" or job.kind != "reconcile":
                raise ReconciliationConflict("reconciliation job is unavailable")
            try:
                if not job.action_key.startswith("reconcile:"):
                    raise ValueError
                intent_id = UUID(job.action_key.removeprefix("reconcile:"))
            except ValueError:
                raise ReconciliationConflict("invalid reconciliation job") from None
        result = await reconcile_unknown_publication(
            settings, leases, lease, intent_id, http_client
        )
        if result.status == "unresolved" and 1 <= lease.attempt <= len(_RETRY_DELAYS_SECONDS):
            async with leases.fenced_transaction(lease) as session:
                review, attempt, _ = await _load_expected(session, lease, intent_id)
                count = (review.usage or {}).get("publication_reconciliation_reads", 0)
                if type(count) is not int or count < 0:
                    raise ReconciliationConflict("invalid reconciliation allowance")
                if attempt.status != "unknown" or review.publication_status != "unknown":
                    raise ReconciliationConflict("publication changed during reconciliation")
                retry = count < settings.max_tool_calls
            if retry:
                raise RetryReconciliation(_RETRY_DELAYS_SECONDS[lease.attempt - 1])

    return handle


async def find_published_review(
    github: GitHubReadClient,
    identity: PullRequestIdentity,
    *,
    expected_author_id: int,
    expected_commit: str,
    marker: str,
    expected_body: str,
    max_pages: int = 3,
) -> ReconciliationResult:
    """Find one exact submitted review, or remain unresolved; never retry a write.

    The caller must supply the authenticated author's ID captured before sending
    and a client whose requests are guarded and budgeted. This read-only helper
    neither updates publication state nor proves a missing review was not sent.
    """
    if (
        type(expected_author_id) is not int
        or expected_author_id < 1
        or not re.fullmatch(r"[0-9a-f]{40}", expected_commit)
        or not marker
        or len(marker) > 255
        or expected_body.count(marker) != 1
        or len(expected_body.encode()) > 65_536
        or type(max_pages) is not int
        or not 1 <= max_pages <= 10
    ):
        raise ValueError("invalid reconciliation identity")
    matches: dict[int, str] = {}
    seen: set[int] = set()
    try:
        for page in range(1, max_pages + 1):
            reviews, has_next = await github.list_pull_request_reviews(
                identity, page=page, per_page=100
            )
            for value in reviews:
                if not isinstance(value, dict):
                    return ReconciliationResult("unresolved")
                review_id = value.get("id")
                if type(review_id) is not int or review_id < 1 or review_id in seen:
                    return ReconciliationResult("unresolved")
                seen.add(review_id)
                author = value.get("user")
                if (
                    not isinstance(author, dict)
                    or type(author.get("id")) is not int
                    or author["id"] != expected_author_id
                    or value.get("state") != "COMMENTED"
                    or value.get("commit_id") != expected_commit
                    or value.get("body") != expected_body
                ):
                    continue
                review_url = value.get("html_url")
                if not isinstance(review_url, str):
                    return ReconciliationResult("unresolved")
                try:
                    parsed = urlparse(review_url)
                    valid_url = (
                        parsed.scheme == "https"
                        and parsed.hostname == "github.com"
                        and parsed.username is None
                        and parsed.password is None
                        and parsed.port is None
                        and not parsed.query
                        and parsed.fragment == f"pullrequestreview-{review_id}"
                        and parsed.path.casefold()
                        == f"/{identity.owner}/{identity.repo}/pull/{identity.number}".casefold()
                    )
                except ValueError:
                    valid_url = False
                if not valid_url:
                    return ReconciliationResult("unresolved")
                matches[review_id] = review_url
            if not has_next:
                if len(matches) > 1:
                    return ReconciliationResult("ambiguous")
                if len(matches) == 1:
                    review_id, review_url = next(iter(matches.items()))
                    return ReconciliationResult("matched", review_id, review_url)
                return ReconciliationResult("unresolved")
    except GitHubReadError:
        return ReconciliationResult("unresolved")
    return ReconciliationResult("unresolved")
