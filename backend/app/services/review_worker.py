"""Lease-bound execution adapter for the composed review graph."""

from __future__ import annotations

import sys
from collections.abc import Mapping

import httpx
import psycopg
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import ReviewFile
from app.graph.fenced_checkpointer import FencedPostgresSaver
from app.graph.review import build_review_graph
from app.integrations.model_provider import ModelProvider
from app.services.budget_dispatch import BudgetedDispatch
from app.services.budget_ledger import BudgetLedger
from app.services.budgets import BudgetExceeded, BudgetLimits
from app.services.changed_files import ChangedFilesError
from app.services.github import GitHubReadError
from app.services.graph_jobs import GraphJobHandler, RecoverableGraph
from app.services.job_failure import FailureCode, TerminalJobFailure
from app.services.job_leases import JobLease, JobLeaseService, LeaseLostError
from app.services.review_generation import NoReviewableContext, ReviewGenerationError
from app.services.snapshots import SnapshotError
from app.services.worker_dispatch import JobHandler


def review_handlers(
    settings: Settings,
    factory: async_sessionmaker[AsyncSession],
    leases: JobLeaseService,
    http_client: httpx.AsyncClient,
    provider: ModelProvider,
) -> Mapping[str, JobHandler]:
    """Create handlers with one budget clock per active leased invocation.

    Validate limits before any jobs are claimed. This adapter does not itself
    supervise leases, own clients, or decide how failures are retried.
    """
    limits = BudgetLimits.from_settings(settings)

    async def handle(lease: JobLease) -> None:
        ledger = BudgetLedger(limits, leases, lease)
        dispatch = BudgetedDispatch(ledger, leases, lease)

        def build(saver: FencedPostgresSaver) -> RecoverableGraph:
            return build_review_graph(
                settings=settings,
                http_client=http_client,
                provider=provider,
                leases=leases,
                lease=lease,
                dispatch=dispatch,
                checkpointer=saver,
            )

        await ledger.start_active()
        try:
            try:
                await GraphJobHandler(factory, leases, settings.checkpoint_database_url, build)(
                    lease
                )
            except NoReviewableContext:
                async with leases.fenced_transaction(lease) as session:
                    reasons = list(
                        await session.scalars(
                            select(ReviewFile.skip_reason).where(
                                ReviewFile.review_id == lease.review_id
                            )
                        )
                    )
                code: FailureCode = (
                    "unsupported_scope"
                    if reasons
                    and all(
                        reason in {"unsupported_language", "generated_or_vendor"}
                        for reason in reasons
                    )
                    else "no_context"
                )
                raise TerminalJobFailure(code) from None
            except GitHubReadError as exc:
                github_codes: dict[str, FailureCode] = {
                    "rate_limited": "github_rate_limited",
                    "permission": "github_permission",
                    "not_found": "github_not_found",
                    "transient": "github_transient",
                }
                raise TerminalJobFailure(github_codes.get(exc.kind, "github_error")) from None
            except ChangedFilesError:
                raise TerminalJobFailure("invalid_files") from None
            except SnapshotError:
                raise TerminalJobFailure("invalid_snapshot") from None
            except ReviewGenerationError:
                raise TerminalJobFailure("review_error") from None
            except BudgetExceeded as exc:
                raise TerminalJobFailure("budget_exhausted", budget_kind=exc.kind) from None
            except TimeoutError:
                raise TerminalJobFailure("timeout") from None
            except (TerminalJobFailure, LeaseLostError, SQLAlchemyError, psycopg.Error):
                # Ownership and database failures remain eligible for recovery.
                raise
            except Exception:
                # Unexpected application errors are not transient provider retries.
                raise TerminalJobFailure("unexpected_error") from None
        finally:
            in_flight_failure = sys.exc_info()[0] is not None
            try:
                await ledger.stop_active()
            except LeaseLostError:
                if not in_flight_failure:
                    raise

    return {"start": handle, "resume": handle}
