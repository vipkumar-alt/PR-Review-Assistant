"""Checkpoint-safe acquisition graph foundation; not a complete review graph."""

from __future__ import annotations

import asyncio
from typing import TypedDict

import httpx
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.config import Settings
from app.services.budget_dispatch import BudgetedDispatch
from app.services.github import GitHubReadClient
from app.services.initial_context import build_initial_context
from app.services.job_leases import JobLease, JobLeaseService
from app.services.review_acquisition import acquire_review_inputs
from app.services.review_scope import select_review_scope


class AcquisitionState(TypedDict, total=False):
    review_id: str
    file_ids: list[str]
    eligible_file_ids: list[str]
    context_range_count: int


def build_acquisition_graph(
    *,
    settings: Settings,
    http_client: httpx.AsyncClient,
    leases: JobLeaseService,
    lease: JobLease,
    dispatch: BudgetedDispatch,
    checkpointer: BaseCheckpointSaver | None,
    include_scope: bool = False,
    include_context: bool = False,
) -> object:
    """Build a single acquisition node using runtime-only clients and lease.

    A caller must start and stop the active budget clock around invocation.
    This graph does not review code, pause for a decision, or publish anything.
    """
    github = GitHubReadClient(
        http_client, token=settings.github_token, before_attempt=dispatch.before_github_attempt
    )
    if include_context and not include_scope:
        raise ValueError("context requires scope selection")

    async def acquire(state: AcquisitionState) -> AcquisitionState:
        if state.get("review_id") != str(lease.review_id):
            raise ValueError("graph review does not match active lease")
        async with asyncio.timeout(await dispatch.remaining_seconds()):
            _, ids = await acquire_review_inputs(
                github,
                leases,
                lease,
                max_changed_files=settings.max_changed_files,
                max_diff_lines=settings.max_diff_lines,
            )
        return {"file_ids": [str(value) for value in ids]}

    builder = StateGraph(AcquisitionState)
    builder.add_node("acquire", acquire)
    builder.add_edge(START, "acquire")
    if include_scope:

        async def scope(state: AcquisitionState) -> AcquisitionState:
            if state.get("review_id") != str(lease.review_id):
                raise ValueError("graph review does not match active lease")
            async with asyncio.timeout(await dispatch.remaining_seconds()):
                ids = await select_review_scope(github, leases, lease, settings)
            return {"eligible_file_ids": [str(value) for value in ids]}

        builder.add_node("scope", scope)
        builder.add_edge("acquire", "scope")
        if include_context:

            async def context(state: AcquisitionState) -> AcquisitionState:
                if state.get("review_id") != str(lease.review_id):
                    raise ValueError("graph review does not match active lease")
                await dispatch.reserve_initial_context_round()
                async with asyncio.timeout(await dispatch.remaining_seconds()):
                    count = await build_initial_context(github, leases, lease, settings)
                return {"context_range_count": count}

            builder.add_node("context", context)
            builder.add_edge("scope", "context")
            builder.add_edge("context", END)
        else:
            builder.add_edge("scope", END)
    else:
        builder.add_edge("acquire", END)
    return builder.compile(checkpointer=checkpointer)


def build_retrieval_graph(
    *,
    settings: Settings,
    http_client: httpx.AsyncClient,
    leases: JobLeaseService,
    lease: JobLease,
    dispatch: BudgetedDispatch,
    checkpointer: BaseCheckpointSaver | None,
) -> object:
    """Build the complete snapshot, scope, and initial-context subgraph.

    This is a reusable retrieval component; review generation and human
    interruption are intentionally implemented by later workflow stages.
    """
    return build_acquisition_graph(
        settings=settings,
        http_client=http_client,
        leases=leases,
        lease=lease,
        dispatch=dispatch,
        checkpointer=checkpointer,
        include_scope=True,
        include_context=True,
    )
