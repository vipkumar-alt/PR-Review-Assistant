"""Build a deterministic, read-only preview of a proposed COMMENT review."""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Decision, Finding, Review
from app.graph.contracts import CandidateFinding, ReviewOutput
from app.services.finding_validation import validate_candidates_in_session
from app.services.snapshots import PullRequestSnapshot


class PreviewNotFound(LookupError):
    """Review not found."""


class PreviewConflict(ValueError):
    """The requested selection or snapshot cannot be previewed safely."""


def _text(value: str) -> str:
    """Escape untrusted text so it is not interpreted as Markdown or mentions."""
    escaped = html.escape(value, quote=False).replace("@", "&#64;")
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|>~])", r"\\\1", escaped)


def _comment(finding: CandidateFinding) -> str:
    return (
        f"**{_text(finding.title)}** ({finding.severity}, {finding.category})\n\n"
        f"{_text(finding.explanation)}\n\n"
        f"**Failure scenario:** {_text(finding.failure_scenario)}\n\n"
        f"**Suggested fix:** {_text(finding.suggested_fix)}"
    )


def build_comment_payload(
    review_id: UUID, preview_id: UUID, head_sha: str, findings: tuple[CandidateFinding, ...]
) -> dict[str, Any]:
    """Format already validated findings; this function performs no I/O."""
    if not findings:
        raise PreviewConflict("select at least one distinct finding")
    marker = f"<!-- pr-review-assistant:{review_id}:{preview_id} -->"
    body_parts = ["Review findings prepared by PR Code Review Assistant.", marker]
    comments: list[dict[str, Any]] = []
    for finding in findings:
        text = _comment(finding)
        if finding.location.side == "RIGHT":
            comment: dict[str, Any] = {
                "path": finding.location.path,
                "line": finding.location.end_line,
                "side": "RIGHT",
                "body": text,
            }
            if finding.location.start_line != finding.location.end_line:
                comment.update(start_line=finding.location.start_line, start_side="RIGHT")
            comments.append(comment)
        else:
            body_parts.append(
                f"**{_text(finding.location.path)} (old side, "
                f"lines {finding.location.start_line}–{finding.location.end_line}):**\n\n{text}"
            )
    payload: dict[str, Any] = {
        "commit_id": head_sha,
        "event": "COMMENT",
        "body": "\n\n".join(body_parts),
        "comments": comments,
    }
    if len(payload["body"].encode()) > 65_536 or any(
        len(comment["body"].encode()) > 65_536 for comment in comments
    ):
        raise PreviewConflict("preview exceeds GitHub's supported text limits")
    return payload


async def build_publication_preview(
    factory: async_sessionmaker[AsyncSession],
    *,
    review_id: UUID,
    draft_revision: int,
    finding_ids: list[str],
    preview_id: UUID,
) -> dict[str, Any]:
    """Validate saved content and build a preview; perform no GitHub requests or writes.

    Future publication must regenerate and compare this payload under a frozen
    decision and recheck the live snapshot before any write.
    """
    async with factory.begin() as session:
        return await build_publication_preview_in_session(
            session,
            review_id=review_id,
            draft_revision=draft_revision,
            finding_ids=finding_ids,
            preview_id=preview_id,
        )


async def build_publication_preview_in_session(
    session: AsyncSession,
    *,
    review_id: UUID,
    draft_revision: int,
    finding_ids: list[str],
    preview_id: UUID,
) -> dict[str, Any]:
    """Regenerate a preview inside the caller's review-locked transaction."""
    if not finding_ids or len(finding_ids) > 100 or len(set(finding_ids)) != len(finding_ids):
        raise PreviewConflict("select at least one distinct finding")
    review = await session.scalar(select(Review).where(Review.id == review_id).with_for_update())
    if review is None or review.deletion_requested:
        raise PreviewNotFound
    if (
        review.status != "awaiting_approval"
        or review.cancellation_requested
        or review.draft_revision != draft_revision
    ):
        raise PreviewConflict("draft is no longer available for preview")
    if await session.scalar(select(Decision.id).where(Decision.review_id == review_id).limit(1)):
        raise PreviewConflict("a decision has already been saved")
    rows = list(
        await session.scalars(
            select(Finding)
            .where(
                Finding.review_id == review_id,
                Finding.draft_revision == draft_revision,
                Finding.stable_id.in_(finding_ids),
            )
            .order_by(Finding.stable_id)
        )
    )
    if len(rows) != len(finding_ids) or any(
        row.disposition not in {"accepted", "edited"} for row in rows
    ):
        raise PreviewConflict("selection contains unavailable or unapproved findings")
    try:
        snapshot = PullRequestSnapshot.model_validate(review.snapshot_data)
        findings = tuple(
            CandidateFinding.model_validate_json(json.dumps(row.current)) for row in rows
        )
        report = await validate_candidates_in_session(
            ReviewOutput(outcome="findings", findings=findings), session, review_id
        )
    except ValueError:
        raise PreviewConflict("snapshot or evidence is invalid") from None
    if report.rejected or len(report.accepted) != len(findings):
        raise PreviewConflict("selection contains unsupported or duplicate findings")
    if (
        review.repo_identity != f"{snapshot.base_repository.owner}/{snapshot.base_repository.name}"
        or review.pr_number != snapshot.pull_number
    ):
        raise PreviewConflict("snapshot identity changed")
    payload = build_comment_payload(review_id, preview_id, snapshot.head_sha, findings)
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    result = {
        "review_id": str(review_id),
        "preview_id": str(preview_id),
        "draft_revision": draft_revision,
        "finding_ids": [row.stable_id for row in rows],
        "snapshot": {
            "repo_identity": review.repo_identity,
            "pull_number": snapshot.pull_number,
            "base_sha": snapshot.base_sha,
            "merge_base_sha": snapshot.merge_base_sha,
            "head_sha": snapshot.head_sha,
        },
        "payload": payload,
        "payload_sha256": hashlib.sha256(encoded).hexdigest(),
    }
    confirmation = {
        key: result[key]
        for key in (
            "review_id",
            "preview_id",
            "draft_revision",
            "finding_ids",
            "snapshot",
            "payload_sha256",
        )
    }
    result["confirmation_sha256"] = hashlib.sha256(
        json.dumps(confirmation, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return result
