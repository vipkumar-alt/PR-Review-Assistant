"""Source cache fencing and cancellation on an isolated PostgreSQL database."""

import base64
import hashlib
import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete, select

from app.db.models import Job, Review, SourceCache, SourceOutcome
from app.db.session import create_engine, create_session_factory
from app.services.cancellation import CancellationRequested, request_cancellation
from app.services.changed_files import ChangedFile
from app.services.github import GitHubReadClient
from app.services.job_leases import JobLeaseService, LeaseLostError
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.source_cache import SourceReader


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "failure_kind"), [(403, "permission"), (429, "rate_limited")]
)
async def test_fenced_cache_limits_and_cancellation(status_code, failure_kind) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    base, merge, head, tree = "b" * 40, "c" * 40, "a" * 40, "d" * 40
    data = b"one\ntwo\n"
    sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    repo = RepositorySnapshot(id=1, owner="owner", name="repo")
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=repo,
        head_repository=repo,
        base_sha=base,
        merge_base_sha=merge,
        head_sha=head,
        changed_files=2,
    )
    file = ChangedFile(filename="one.py", status="modified", sha=sha, additions=1, deletions=1)
    other = ChangedFile(filename="two.py", status="modified", sha=sha, additions=1, deletions=1)
    requests: list[str] = []
    fail_once = True

    def fake(request: httpx.Request) -> httpx.Response:
        nonlocal fail_once
        kind, object_sha = request.url.path.split("/")[-2:]
        requests.append(kind)
        if fail_once:
            fail_once = False
            return httpx.Response(status_code)
        if kind == "commits":
            return httpx.Response(200, json={"sha": object_sha, "tree": {"sha": tree}})
        if kind == "trees":
            return httpx.Response(
                200,
                json={
                    "sha": tree,
                    "truncated": False,
                    "tree": [
                        {
                            "path": "one.py",
                            "type": "blob",
                            "mode": "100644",
                            "sha": sha,
                            "size": len(data),
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "sha": sha,
                "size": len(data),
                "encoding": "base64",
                "content": base64.b64encode(data).decode(),
            },
        )

    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id,
                    pr_url="https://github.com/owner/repo/pull/1",
                    base_sha=base,
                    merge_base_sha=merge,
                    head_sha=head,
                )
            )
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        lease = await leases.claim("source-test", 60)
        assert lease is not None and lease.review_id == review_id
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            reader = SourceReader(
                GitHubReadClient(client),
                snapshot,
                (file, other),
                leases,
                lease,
                max_file_bytes=100,
                max_context_bytes=100,
                max_context_files=1,
            )
            failed = await reader.read(file, "RIGHT", start_line=1, end_line=2)
            assert failed.status == "provider_error" and failed.failure_kind == failure_kind
            async with factory() as session:
                recorded = await session.scalar(
                    select(SourceOutcome).where(
                        SourceOutcome.review_id == review_id, SourceOutcome.path == file.filename
                    )
                )
                assert recorded is not None and recorded.status == "provider_error"
                assert recorded.failure_kind == failure_kind
            result = await reader.read(file, "RIGHT", start_line=1, end_line=2)
            assert result.status == "available" and result.evidence is not None
            async with factory() as session:
                recorded = await session.scalar(
                    select(SourceOutcome).where(
                        SourceOutcome.review_id == review_id, SourceOutcome.path == file.filename
                    )
                )
                assert recorded is not None and recorded.failure_kind is None
            assert [(line.number, line.text) for line in result.evidence.lines] == [
                (1, "one"),
                (2, "two"),
            ]
            assert result.evidence.revision == head and result.evidence.path == "one.py"
            assert (
                await reader.read(file, "RIGHT", start_line=2, end_line=2)
            ).status == "available"
            assert requests == ["commits", "commits", "trees", "blobs"]
            assert (
                await reader.read(other, "RIGHT", start_line=1, end_line=1)
            ).status == "budget_exhausted"
            assert (
                await reader.read(file, "RIGHT", start_line=0, end_line=1)
            ).status == "invalid_range"
            async with factory() as session:
                cached = list(
                    await session.scalars(
                        select(SourceCache).where(SourceCache.review_id == review_id)
                    )
                )
                assert (
                    len(cached) == 1
                    and cached[0].sha == head
                    and cached[0].content == data.decode()
                )
                outcomes = list(
                    await session.scalars(
                        select(SourceOutcome)
                        .where(SourceOutcome.review_id == review_id)
                        .order_by(SourceOutcome.path)
                    )
                )
                assert [
                    (item.path, item.revision, item.side, item.status) for item in outcomes
                ] == [
                    ("one.py", head, "RIGHT", "available"),
                    ("two.py", head, "RIGHT", "budget_exhausted"),
                ]
            # Even an internally consistent cache row must match the captured blob SHA.
            async with factory.begin() as session:
                item = await session.scalar(
                    select(SourceCache).where(SourceCache.review_id == review_id)
                )
                assert item is not None
                item.content = "tampered\n"
                item.byte_count = len(item.content.encode())
                item.content_hash = hashlib.sha256(item.content.encode()).hexdigest()
            with pytest.raises(ValueError, match="captured file blob"):
                await reader.read(file, "RIGHT", start_line=1, end_line=1)
            async with factory.begin() as session:
                item = await session.scalar(
                    select(SourceCache).where(SourceCache.review_id == review_id)
                )
                assert item is not None
                item.content = data.decode()
                item.byte_count = len(data)
                item.content_hash = hashlib.sha256(data).hexdigest()
            assert await request_cancellation(factory, review_id)
            with pytest.raises(CancellationRequested):
                await reader.read(file, "RIGHT", start_line=1, end_line=1)
            with pytest.raises(CancellationRequested):
                await reader.read(other, "RIGHT", start_line=1, end_line=1)
            assert requests == ["commits", "commits", "trees", "blobs"]
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["binary", "oversized", "unavailable"])
async def test_skipped_source_is_durable_and_lease_fenced(expected: str) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id = uuid4()
    base, merge, head, tree = "b" * 40, "c" * 40, "a" * 40, "d" * 40
    data = b"\x00abc" if expected == "binary" else b"abcdef"
    sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    repo = RepositorySnapshot(id=1, owner="owner", name="repo")
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=repo,
        head_repository=repo,
        base_sha=base,
        merge_base_sha=merge,
        head_sha=head,
        changed_files=1,
    )
    file = ChangedFile(filename="file.py", status="modified", sha=sha, additions=1, deletions=1)

    def fake(request: httpx.Request) -> httpx.Response:
        kind, object_sha = request.url.path.split("/")[-2:]
        if expected == "unavailable":
            return httpx.Response(404)
        if kind == "commits":
            return httpx.Response(200, json={"sha": object_sha, "tree": {"sha": tree}})
        if kind == "trees":
            return httpx.Response(
                200,
                json={
                    "sha": tree,
                    "truncated": False,
                    "tree": [
                        {
                            "path": file.filename,
                            "type": "blob",
                            "mode": "100644",
                            "sha": sha,
                            "size": len(data),
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "sha": sha,
                "size": len(data),
                "encoding": "base64",
                "content": base64.b64encode(data).decode(),
            },
        )

    try:
        async with factory.begin() as session:
            session.add(
                Review(
                    id=review_id,
                    pr_url="https://github.com/owner/repo/pull/1",
                    base_sha=base,
                    merge_base_sha=merge,
                    head_sha=head,
                )
            )
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
        lease = await leases.claim("outcome-test", 60)
        assert lease is not None and lease.review_id == review_id
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            reader = SourceReader(
                GitHubReadClient(client),
                snapshot,
                (file,),
                leases,
                lease,
                max_file_bytes=1 if expected == "oversized" else 100,
                max_context_bytes=100,
                max_context_files=1,
            )
            assert (await reader.read(file, "RIGHT", start_line=1, end_line=1)).status == expected
            async with factory() as session:
                outcome = await session.scalar(
                    select(SourceOutcome).where(SourceOutcome.review_id == review_id)
                )
                assert outcome is not None and (outcome.status, outcome.revision, outcome.path) == (
                    expected,
                    head,
                    file.filename,
                )
                assert (
                    await session.scalar(
                        select(SourceCache.id).where(SourceCache.review_id == review_id)
                    )
                    is None
                )
            await leases.complete(lease)
            with pytest.raises(LeaseLostError):
                await reader.read(file, "RIGHT", start_line=1, end_line=1)
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id == review_id))
        await engine.dispose()
