"""Freeze save-local decisions and enqueue graph resumption atomically."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Decision, Finding, Job, Review


class DecisionConflictError(ValueError):
    """The requested decision conflicts with the current persisted draft."""


class ReviewNotFoundError(LookupError):
    """The requested review is absent."""


async def save_local_decision(
    factory: async_sessionmaker[AsyncSession],
    *,
    review_id: UUID,
    draft_revision: int,
    finding_ids: list[str],
    idempotency_key: str,
) -> UUID:
    """Freeze saved findings and enqueue one resume job in the same transaction.

    Publishing decisions require the later publication protocol and are not
    accepted here. Selected content is always loaded from application records.
    """
    if not idempotency_key.strip() or len(idempotency_key) > 255:
        raise ValueError("invalid idempotency key")
    if len(set(finding_ids)) != len(finding_ids):
        raise ValueError("duplicate finding IDs")
    selected_ids = sorted(finding_ids)
    async with factory.begin() as session:
        review = await session.scalar(
            select(Review).where(Review.id == review_id).with_for_update()
        )
        if review is None:
            raise ReviewNotFoundError("review not found")
        existing = await session.scalar(
            select(Decision).where(
                Decision.review_id == review_id, Decision.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            if (
                existing.action != "save"
                or existing.draft_revision != draft_revision
                or existing.frozen_content.get("selected_ids") != selected_ids
            ):
                raise DecisionConflictError("idempotency key reused with different decision")
            return existing.id
        if (
            review.status != "awaiting_approval"
            or review.cancellation_requested
            or review.deletion_requested
        ):
            raise DecisionConflictError("review is not awaiting a decision")
        if review.draft_revision != draft_revision:
            raise DecisionConflictError("draft revision changed")
        existing_final = await session.scalar(
            select(Decision.id).where(
                Decision.review_id == review_id,
                Decision.draft_revision == draft_revision,
                Decision.action == "save",
            )
        )
        if existing_final is not None:
            raise DecisionConflictError("a decision already exists for this draft")
        findings = list(
            await session.scalars(
                select(Finding)
                .where(
                    Finding.review_id == review_id,
                    Finding.draft_revision == draft_revision,
                    Finding.stable_id.in_(selected_ids),
                )
                .order_by(Finding.stable_id)
            )
        )
        if len(findings) != len(selected_ids) or any(
            item.disposition not in {"accepted", "edited"} for item in findings
        ):
            raise DecisionConflictError("selected findings are missing or not accepted")
        content = {"selected_ids": selected_ids, "findings": [item.current for item in findings]}
        snapshot = {
            "base_sha": review.base_sha,
            "merge_base_sha": review.merge_base_sha,
            "head_sha": review.head_sha,
            "repo_identity": review.repo_identity,
        }
        payload_hash = hashlib.sha256(
            json.dumps(
                {"content": content, "snapshot": snapshot},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        decision_id = uuid4()
        session.add(
            Decision(
                id=decision_id,
                review_id=review_id,
                draft_revision=draft_revision,
                action="save",
                frozen_content=content,
                snapshot=snapshot,
                payload_hash=payload_hash,
                idempotency_key=idempotency_key,
            )
        )
        session.add(
            Job(
                review_id=review_id,
                kind="resume",
                status="queued",
                action_key=f"decision:{decision_id}",
            )
        )
        await append_event(
            session,
            review_id=review_id,
            event_type="decision_saved",
            stage="awaiting_approval",
            payload={"draft_revision": draft_revision},
        )
        return decision_id
