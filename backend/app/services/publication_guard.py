"""Read-only preflight for a frozen publication decision; never sends a review."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import Decision, Finding, Job, Review
from app.graph.contracts import CandidateFinding, ReviewOutput
from app.services.budget_dispatch import BudgetedDispatch
from app.services.cancellation import check_cancellation
from app.services.finding_validation import validate_candidates_in_session
from app.services.github import GitHubReadClient, parse_pull_request_url
from app.services.job_leases import JobLease, JobLeaseService
from app.services.publication_preview import build_comment_payload
from app.services.snapshots import PullRequestSnapshot, SnapshotError, capture_snapshot


class PublicationGuardError(ValueError):
    """A frozen publication cannot safely proceed."""


class StalePublicationError(PublicationGuardError):
    """The pull request no longer matches the reviewed snapshot."""


@dataclass(frozen=True, slots=True)
class PublicationPreflight:
    """Ephemeral result bound to a lease, snapshot, token and authenticated account."""

    review_id: UUID
    job_id: UUID
    lease_attempt: int
    snapshot: PullRequestSnapshot
    pr_url: str
    author_id: int
    expires_at: float
    token_digest: bytes = field(repr=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


async def _validated_decision(
    leases: JobLeaseService, lease: JobLease
) -> tuple[PullRequestSnapshot, str]:
    async with leases.fenced_transaction(lease) as session:
        return await validate_decision_in_session(session, lease)


async def validate_decision_in_session(
    session: AsyncSession, lease: JobLease
) -> tuple[PullRequestSnapshot, str]:
    """Validate all frozen publication data while the caller holds its lease fence."""
    review = await session.get(Review, lease.review_id)
    job = await session.get(Job, lease.job_id)
    if (
        review is None
        or review.cancellation_requested
        or review.deletion_requested
        or review.status not in {"awaiting_approval", "running"}
        or review.publication_status != "pending"
        or job is None
        or lease.kind != "publish"
        or job.kind != "publish"
        or not job.action_key.startswith("decision:")
    ):
        raise PublicationGuardError("publication is not eligible")
    try:
        decision_id = UUID(job.action_key.removeprefix("decision:"))
    except ValueError:
        raise PublicationGuardError("invalid decision reference") from None
    decision = await session.get(Decision, decision_id)
    if (
        decision is None
        or decision.review_id != review.id
        or decision.action != "publish"
        or decision.draft_revision != review.draft_revision
    ):
        raise PublicationGuardError("decision does not match the draft")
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
        ):
            raise PublicationGuardError("captured snapshot does not match the decision")
        frozen = decision.frozen_content
        ids = frozen["selected_ids"]
        if (
            not isinstance(ids, list)
            or not ids
            or len(ids) > 100
            or not all(isinstance(item, str) for item in ids)
            or sorted(set(ids)) != ids
        ):
            raise PublicationGuardError("invalid frozen selection")
        rows = list(
            await session.scalars(
                select(Finding)
                .where(
                    Finding.review_id == review.id,
                    Finding.draft_revision == review.draft_revision,
                    Finding.stable_id.in_(ids),
                )
                .order_by(Finding.stable_id)
            )
        )
        if (
            len(rows) != len(ids)
            or any(row.disposition not in {"accepted", "edited"} for row in rows)
            or [row.current for row in rows] != frozen["findings"]
        ):
            raise PublicationGuardError("frozen findings changed")
        findings = tuple(
            CandidateFinding.model_validate_json(json.dumps(row.current)) for row in rows
        )
        report = await validate_candidates_in_session(
            ReviewOutput(outcome="findings", findings=findings), session, review.id
        )
        if report.rejected or len(report.accepted) != len(findings):
            raise PublicationGuardError("finding evidence cannot be verified")
        payload = build_comment_payload(review.id, decision.id, snapshot.head_sha, findings)
        if payload != frozen["payload"] or not hmac.compare_digest(
            _digest(payload), decision.payload_hash
        ):
            raise PublicationGuardError("frozen payload changed")
        confirmation = {
            "review_id": str(review.id),
            "preview_id": str(decision.id),
            "draft_revision": review.draft_revision,
            "finding_ids": ids,
            "snapshot": expected_snapshot,
            "payload_sha256": decision.payload_hash,
        }
        expected = frozen["confirmation_sha256"]
        if not isinstance(expected, str) or not hmac.compare_digest(
            _digest(confirmation), expected
        ):
            raise PublicationGuardError("frozen confirmation changed")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, PublicationGuardError):
            raise
        raise PublicationGuardError("invalid frozen publication data") from None
    return snapshot, review.pr_url


async def preflight_publication(
    settings: Settings,
    leases: JobLeaseService,
    lease: JobLease,
    dispatch: BudgetedDispatch,
    http_client: httpx.AsyncClient,
) -> PublicationPreflight:
    """Revalidate local records and live comparison without any GitHub write.

    A configured token does not prove permission to review the PR. Future write
    handling must enforce permission errors and uncertainty separately.
    """
    if not settings.enable_github_publish:
        raise PublicationGuardError("publication is disabled")
    if settings.github_token is None or not settings.github_token.get_secret_value().strip():
        raise PublicationGuardError("GitHub token is missing")
    await check_cancellation(leases, lease)
    snapshot, pr_url = await _validated_decision(leases, lease)
    github = GitHubReadClient(
        http_client, token=settings.github_token, before_attempt=dispatch.before_github_attempt
    )
    try:
        async with asyncio.timeout(await dispatch.remaining_seconds()):
            current = await capture_snapshot(github, parse_pull_request_url(pr_url))
    except SnapshotError:
        raise PublicationGuardError("could not verify the current pull request snapshot") from None
    if current != snapshot:
        raise StalePublicationError("pull request snapshot is stale")
    async with asyncio.timeout(await dispatch.remaining_seconds()):
        author_id = await github.get_authenticated_user_id()
    await check_cancellation(leases, lease)
    after, after_url = await _validated_decision(leases, lease)
    if after != snapshot or after_url != pr_url:
        raise PublicationGuardError("publication changed during preflight")
    return PublicationPreflight(
        review_id=lease.review_id,
        job_id=lease.job_id,
        lease_attempt=lease.attempt,
        snapshot=snapshot,
        pr_url=pr_url,
        author_id=author_id,
        expires_at=time.monotonic() + 15,
        token_digest=hashlib.sha256(settings.github_token.get_secret_value().encode()).digest(),
    )
