"""Lease-bound LangGraph job handler, parameterized by a future graph builder."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, StateSnapshot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.events import append_event
from app.db.models import Decision, Job, Review
from app.graph.fenced_checkpointer import FencedPostgresSaver, fenced_checkpointer
from app.observability.langsmith import LANGSMITH_ROOT_RUN_NAME
from app.services.cancellation import check_cancellation
from app.services.job_leases import JobLease, JobLeaseService
from app.services.reconciliation import CheckpointObservation, reconcile_checkpoint


class RecoverableGraph(Protocol):
    """Subset of the compiled async LangGraph interface required by the worker."""

    async def aget_state(self, config: RunnableConfig, **kwargs: Any) -> StateSnapshot: ...

    async def ainvoke(self, input: Any, config: RunnableConfig, **kwargs: Any) -> Any: ...


GraphBuilder = Callable[[FencedPostgresSaver], RecoverableGraph]


class GraphRecoveryError(RuntimeError):
    """The stored job, decision or checkpoint cannot be safely reconciled."""


class GraphJobHandler:
    """Start or resume a graph under the dispatcher's lease and thread lock.

    This handler never publishes to GitHub and never accepts browser-supplied
    graph state.
    """

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        leases: JobLeaseService,
        checkpoint_url: str,
        build_graph: GraphBuilder,
    ) -> None:
        self._factory = factory
        self._leases = leases
        self._checkpoint_url = checkpoint_url
        self._build_graph = build_graph

    async def __call__(self, lease: JobLease) -> None:
        if lease.kind not in {"start", "resume"}:
            raise GraphRecoveryError("unsupported graph job kind")
        await check_cancellation(self._leases, lease)
        decision_id = await self._decision_for_job(lease) if lease.kind == "resume" else None
        config: RunnableConfig = {
            "run_name": LANGSMITH_ROOT_RUN_NAME,
            "configurable": {"thread_id": str(lease.review_id)},
        }
        async with fenced_checkpointer(self._checkpoint_url, lease) as checkpointer:
            graph = self._build_graph(checkpointer)
            before = await graph.aget_state(config)
            has_checkpoint = bool(before.config.get("configurable", {}).get("checkpoint_id"))
            interrupted = any(task.interrupts for task in before.tasks)
            if has_checkpoint:
                self._validate_review_state(before, lease)
            if not has_checkpoint:
                if decision_id is not None:
                    raise GraphRecoveryError("resume job has no checkpoint")
                await self._set_running(lease)
                await graph.ainvoke({"review_id": str(lease.review_id)}, config)
            elif interrupted:
                if decision_id is None:
                    await self._reconcile(lease, before, decision_id=None)
                    return
                await self._set_running(lease)
                await graph.ainvoke(Command(resume=str(decision_id)), config)
            elif before.next:
                await self._set_running(lease)
                await graph.ainvoke(None, config)
            else:
                await self._reconcile(lease, before, decision_id=decision_id)
                return
            await check_cancellation(self._leases, lease)
            after = await graph.aget_state(config)
            self._validate_review_state(after, lease)
            await self._reconcile(lease, after, decision_id=decision_id)

    @staticmethod
    def _validate_review_state(state: StateSnapshot, lease: JobLease) -> None:
        if not isinstance(state.values, dict) or state.values.get("review_id") != str(
            lease.review_id
        ):
            raise GraphRecoveryError("checkpoint does not match the leased review")

    async def _decision_for_job(self, lease: JobLease) -> UUID:
        async with self._leases.fenced_transaction(lease) as session:
            job = await session.get(Job, lease.job_id)
            if job is None or not job.action_key.startswith("decision:"):
                raise GraphRecoveryError("resume job has no decision reference")
            try:
                decision_id = UUID(job.action_key.removeprefix("decision:"))
            except ValueError:
                raise GraphRecoveryError("resume job has invalid decision reference") from None
            review = await session.get(Review, lease.review_id)
            decision = await session.get(Decision, decision_id)
            if (
                review is None
                or decision is None
                or decision.review_id != review.id
                or decision.draft_revision != review.draft_revision
                or decision.action != "save"
                or decision.snapshot
                != {
                    "base_sha": review.base_sha,
                    "merge_base_sha": review.merge_base_sha,
                    "head_sha": review.head_sha,
                    "repo_identity": review.repo_identity,
                }
            ):
                raise GraphRecoveryError("resume decision does not match review draft")
            return decision_id

    async def _set_running(self, lease: JobLease) -> None:
        async with self._leases.fenced_transaction(lease) as session:
            review = await session.get(Review, lease.review_id)
            if review is None or review.status not in {"queued", "running", "awaiting_approval"}:
                raise GraphRecoveryError("review cannot enter running state")
            if review.cancellation_requested or review.deletion_requested:
                raise GraphRecoveryError("review is cancelling or being deleted")
            if review.status != "running":
                review.status = "running"
                await append_event(
                    session,
                    review_id=review.id,
                    event_type="status_changed",
                    stage="running",
                    payload={"status": "running"},
                )

    async def _reconcile(
        self, lease: JobLease, state: StateSnapshot, *, decision_id: UUID | None
    ) -> None:
        interrupted = any(task.interrupts for task in state.tasks)
        if interrupted and decision_id is not None:
            raise GraphRecoveryError("graph interrupted again after its final decision")
        if not interrupted and state.next:
            raise GraphRecoveryError("graph returned without finishing or interrupting")
        if not interrupted:
            if decision_id is None or not isinstance(state.values, dict):
                raise GraphRecoveryError("finished graph has no saved decision")
            if state.values.get("decision_id") != str(decision_id):
                raise GraphRecoveryError("finished checkpoint does not match the saved decision")
        status = await reconcile_checkpoint(
            self._leases,
            lease,
            CheckpointObservation(exists=True, interrupted=interrupted, finished=not interrupted),
        )
        if status is None:
            # A duplicate completed resume can be safely acknowledged only when
            # the application has already reached the matching final state.
            async with self._factory() as session:
                review = await session.scalar(select(Review).where(Review.id == lease.review_id))
                if not (not interrupted and review and review.status == "completed"):
                    raise GraphRecoveryError("checkpoint could not be reconciled")
