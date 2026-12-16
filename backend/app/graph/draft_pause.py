"""Replay-safe draft and human-decision stages for a larger review graph."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.db.models import Review
from app.services.cancellation import CancellationRequested
from app.services.draft_persistence import DraftConflict, persist_initial_draft
from app.services.job_leases import JobLease, JobLeaseService
from app.services.review_feedback import FeedbackReview


class DraftPauseState(TypedDict, total=False):
    review_id: str
    draft_revision: int
    decision_id: str


def build_draft_pause_graph(
    *,
    leases: JobLeaseService,
    lease: JobLease,
    generate: Callable[[], Awaitable[FeedbackReview]],
    checkpointer: BaseCheckpointSaver | None,
) -> object:
    """Build post-retrieval stages; runtime dependencies never enter checkpoints.

    The caller supplies a fenced lease and a generator, and must manage the
    active budget clock. This component does not acquire context or publish.
    """
    generation_id = uuid5(NAMESPACE_URL, f"pr-review:{lease.review_id}:initial-draft")

    async def prepare(state: DraftPauseState) -> DraftPauseState:
        if state.get("review_id") != str(lease.review_id):
            raise ValueError("graph review does not match active lease")
        async with leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            if review is None or review.cancellation_requested or review.deletion_requested:
                raise CancellationRequested("review cancellation requested")
            marker = (review.coverage or {}).get("draft_generation")
            if marker is not None:
                if (
                    not isinstance(marker, dict)
                    or marker.get("id") != str(generation_id)
                    or type(marker.get("revision")) is not int
                    or marker["revision"] != review.draft_revision
                    or review.draft_revision != 1
                ):
                    raise DraftConflict("existing draft does not match graph generation")
                return {"draft_revision": review.draft_revision}
            if review.draft_revision != 0:
                raise DraftConflict("draft exists without generation marker")
            coverage = dict(review.coverage or {})
            previous = coverage.get("generation_recovery")
            if previous is not None and (
                not isinstance(previous, dict)
                or set(previous) != {"restarted"}
                or type(previous["restarted"]) is not bool
            ):
                raise DraftConflict("invalid review generation marker")
            restarted = previous is not None
            coverage["generation_recovery"] = {"restarted": restarted}
            review.coverage = coverage
        feedback = await generate()
        if restarted:
            feedback = replace(feedback, partial=True)
        draft = await persist_initial_draft(
            feedback.output, leases, lease, generation_id=generation_id, feedback=feedback
        )
        return {"draft_revision": draft.revision}

    def pause(state: DraftPauseState) -> DraftPauseState:
        if state.get("review_id") != str(lease.review_id) or state.get("draft_revision") != 1:
            raise DraftConflict("graph has no matching draft")
        decision = interrupt({"draft_revision": state["draft_revision"]})
        try:
            decision_id = str(UUID(decision))
        except (TypeError, ValueError, AttributeError):
            raise ValueError("invalid decision reference") from None
        return {"decision_id": decision_id}

    builder = StateGraph(DraftPauseState)
    builder.add_node("prepare_draft", prepare)
    builder.add_node("await_decision", pause)
    builder.add_edge(START, "prepare_draft")
    builder.add_edge("prepare_draft", "await_decision")
    builder.add_edge("await_decision", END)
    return builder.compile(checkpointer=checkpointer)
