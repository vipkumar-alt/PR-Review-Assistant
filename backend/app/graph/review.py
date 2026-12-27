"""Compose retrieval and draft stages with runtime-only dependencies."""

from __future__ import annotations

from typing import Any, TypedDict, cast

import httpx
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.config import Settings
from app.graph.acquisition import build_retrieval_graph
from app.graph.draft_pause import build_draft_pause_graph
from app.integrations.model_provider import ModelProvider
from app.services.budget_dispatch import BudgetedDispatch
from app.services.job_failure import TerminalJobFailure
from app.services.job_leases import JobLease, JobLeaseService
from app.services.read_only_tools import ReadOnlyTools
from app.services.review_feedback import (
    FeedbackReview,
    generate_multi_agent_validated_review,
)


class ReviewGraphState(TypedDict, total=False):
    review_id: str
    file_ids: list[str]
    eligible_file_ids: list[str]
    context_range_count: int
    draft_revision: int
    decision_id: str


def build_review_graph(
    *,
    settings: Settings,
    http_client: httpx.AsyncClient,
    provider: ModelProvider,
    leases: JobLeaseService,
    lease: JobLease,
    dispatch: BudgetedDispatch,
    checkpointer: BaseCheckpointSaver,
) -> Any:
    """Build a review graph; caller owns active-clock and worker lifecycle.

    Runtime dependencies remain outside checkpoint state.
    """
    retrieval = build_retrieval_graph(
        settings=settings,
        http_client=http_client,
        leases=leases,
        lease=lease,
        dispatch=dispatch,
        checkpointer=None,
    )
    tools = ReadOnlyTools(settings, http_client, leases, lease, dispatch)

    async def generate() -> FeedbackReview:
        result = await generate_multi_agent_validated_review(
            provider, tools, dispatch, leases, lease
        )
        if not result.output.findings:
            if result.stop_reason == "provider_error":
                raise TerminalJobFailure("model_error", provider_kind=result.provider_kind)
            if result.stop_reason == "budget_exhausted":
                raise TerminalJobFailure("budget_exhausted", budget_kind=result.budget_kind)
        return result

    draft = build_draft_pause_graph(
        leases=leases, lease=lease, generate=generate, checkpointer=None
    )
    builder = StateGraph(ReviewGraphState)
    builder.add_node("retrieval", cast(Any, retrieval))
    builder.add_node("draft", cast(Any, draft))
    builder.add_edge(START, "retrieval")
    builder.add_edge("retrieval", "draft")
    builder.add_edge("draft", END)
    return builder.compile(checkpointer=checkpointer)
