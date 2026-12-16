"""Freeze an exact preview and queue inert publication work transactionally."""

from __future__ import annotations

import hmac
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Decision, Finding, Job, Review
from app.services.publication_preview import (
    PreviewConflict,
    PreviewNotFound,
    build_publication_preview_in_session,
)


class PublicationDisabled(PermissionError):
    """Publication has not been explicitly enabled."""


class PublicationDecisionConflict(ValueError):
    """The confirmation does not match a current, available preview."""


async def freeze_publication_decision(
    factory: async_sessionmaker[AsyncSession],
    *,
    review_id: UUID,
    draft_revision: int,
    finding_ids: list[str],
    preview_id: UUID,
    confirmation_sha256: str,
    idempotency_key: str,
    confirmed: bool,
    publication_enabled: bool,
) -> UUID:
    """Freeze a confirmed preview and enqueue a job no worker currently claims.

    This internal foundation is not exposed by the API and never calls GitHub.
    Live snapshot checking and the publication protocol are separate prerequisites.
    """
    if publication_enabled is not True:
        raise PublicationDisabled("publication is disabled")
    if (
        confirmed is not True
        or not idempotency_key.strip()
        or len(idempotency_key) > 255
        or not re.fullmatch(r"[0-9a-f]{64}", confirmation_sha256)
        or not finding_ids
        or len(finding_ids) > 100
        or len(set(finding_ids)) != len(finding_ids)
    ):
        raise PublicationDecisionConflict("invalid publication confirmation")
    selected = sorted(finding_ids)
    try:
        async with factory.begin() as session:
            review = await session.scalar(
                select(Review).where(Review.id == review_id).with_for_update()
            )
            if review is None or review.deletion_requested:
                raise PublicationDecisionConflict("review is unavailable")
            existing = await session.scalar(
                select(Decision).where(
                    Decision.review_id == review_id, Decision.idempotency_key == idempotency_key
                )
            )
            if existing is not None:
                stored_confirmation = existing.frozen_content.get("confirmation_sha256")
                if (
                    existing.action != "publish"
                    or existing.id != preview_id
                    or existing.draft_revision != draft_revision
                    or existing.frozen_content.get("selected_ids") != selected
                    or not isinstance(stored_confirmation, str)
                    or not hmac.compare_digest(stored_confirmation, confirmation_sha256)
                ):
                    raise PublicationDecisionConflict(
                        "idempotency key conflicts with the frozen decision"
                    )
                return existing.id
            if await session.scalar(select(Decision.id).where(Decision.id == preview_id)):
                raise PublicationDecisionConflict("preview identifier is already in use")
            try:
                preview = await build_publication_preview_in_session(
                    session,
                    review_id=review_id,
                    draft_revision=draft_revision,
                    finding_ids=selected,
                    preview_id=preview_id,
                )
            except (PreviewConflict, PreviewNotFound):
                raise PublicationDecisionConflict("preview is no longer valid") from None
            if not hmac.compare_digest(preview["confirmation_sha256"], confirmation_sha256):
                raise PublicationDecisionConflict("preview confirmation does not match")
            rows = list(
                await session.scalars(
                    select(Finding)
                    .where(
                        Finding.review_id == review_id,
                        Finding.draft_revision == draft_revision,
                        Finding.stable_id.in_(selected),
                    )
                    .order_by(Finding.stable_id)
                )
            )
            snapshot = preview["snapshot"]
            session.add(
                Decision(
                    id=preview_id,
                    review_id=review_id,
                    draft_revision=draft_revision,
                    action="publish",
                    idempotency_key=idempotency_key,
                    payload_hash=preview["payload_sha256"],
                    snapshot=snapshot,
                    frozen_content={
                        "selected_ids": selected,
                        "findings": [item.current for item in rows],
                        "payload": preview["payload"],
                        "confirmation_sha256": confirmation_sha256,
                    },
                )
            )
            session.add(
                Job(
                    review_id=review_id,
                    kind="publish",
                    status="queued",
                    action_key=f"decision:{preview_id}",
                )
            )
            review.publication_status = "pending"
            await append_event(
                session,
                review_id=review_id,
                event_type="publication_decision_saved",
                stage="awaiting_approval",
                payload={"draft_revision": draft_revision},
            )
            return preview_id
    except IntegrityError:
        raise PublicationDecisionConflict(
            "publication decision conflicts with existing work"
        ) from None
