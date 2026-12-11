"""Bounded discovery and cache search with fake GitHub and isolated PostgreSQL."""

import hashlib
import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete

from app.db.models import Job, Review, SourceCache
from app.db.session import create_engine, create_session_factory
from app.services.cancellation import CancellationRequested, request_cancellation
from app.services.context_discovery import discover_directory, search_cached_text
from app.services.github import GitHubReadClient
from app.services.job_leases import JobLeaseService
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot


@pytest.mark.asyncio
async def test_discovery_and_cache_search_are_bounded() -> None:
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
    review_id, other_id = uuid4(), uuid4()
    base, merge, head, root, directory = "b" * 40, "c" * 40, "a" * 40, "d" * 40, "e" * 40
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=RepositorySnapshot(id=1, owner="base", name="repo"),
        head_repository=RepositorySnapshot(id=2, owner="fork", name="repo"),
        base_sha=base,
        merge_base_sha=merge,
        head_sha=head,
        changed_files=1,
    )
    requests: list[str] = []
    truncated_tree = False

    def fake(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        kind, sha = request.url.path.split("/")[-2:]
        if kind == "commits":
            return httpx.Response(200, json={"sha": sha, "tree": {"sha": root}})
        entries = (
            [
                {"path": "src", "sha": directory, "type": "tree", "mode": "040000"},
                {"path": "link", "sha": root, "type": "blob", "mode": "120000"},
            ]
            if sha == root
            else [
                {"path": "b.py", "sha": root, "type": "blob", "mode": "100644"},
                {"path": "a.py", "sha": root, "type": "blob", "mode": "100644"},
            ]
        )
        return httpx.Response(200, json={"sha": sha, "truncated": truncated_tree, "tree": entries})

    def cache(review: object, repo: str, revision: str, path: str, content: str) -> SourceCache:
        return SourceCache(
            review_id=review,
            source_repo=repo,
            sha=revision,
            path=path,
            content=content,
            byte_count=len(content.encode()),
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
        )

    try:
        async with factory.begin() as session:
            session.add_all(
                [
                    Review(
                        id=review_id,
                        pr_url="https://github.com/base/repo/pull/1",
                        base_sha=base,
                        merge_base_sha=merge,
                        head_sha=head,
                    ),
                    Review(id=other_id, pr_url="https://github.com/base/repo/pull/2"),
                ]
            )
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
            session.add_all(
                [
                    cache(review_id, "2", head, "src/a.py", "needle first\nsecond\n"),
                    cache(review_id, "2", head, "src/b.py", "needle second\n"),
                    cache(review_id, "2", head, "src2/excluded.py", "needle\n"),
                    cache(review_id, "1", merge, "src/old.py", "old needle\n"),
                    cache(other_id, "2", head, "src/other.py", "needle\n"),
                ]
            )
        lease = await leases.claim("discovery-test", 60)
        assert lease is not None and lease.review_id == review_id
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            github = GitHubReadClient(client)
            listing = await discover_directory(
                github, snapshot, "RIGHT", "src", leases, lease, max_entries=1
            )
            assert listing.status == "available" and listing.truncated
            assert listing.revision == head and listing.paths[0].path == "src/a.py"
            assert all("/repos/fork/repo/git/" in url for url in requests)
            assert (
                await discover_directory(github, snapshot, "LEFT", "link", leases, lease)
            ).status == "unsafe"
            assert "/repos/base/repo/git/commits/" + merge in requests[-2]
            truncated_tree = True
            assert (
                await discover_directory(github, snapshot, "RIGHT", "", leases, lease)
            ).status == "incomplete_tree"
            with pytest.raises(ValueError):
                await discover_directory(github, snapshot, "RIGHT", "../src", leases, lease)
            result = await search_cached_text(
                snapshot, "RIGHT", "src", "needle", leases, lease, max_files=1
            )
            assert result.scope == "cached_text_only" and result.truncated
            assert result.searched_paths == ("src/a.py",)
            assert [(m.path, m.line, m.text) for m in result.matches] == [
                ("src/a.py", 1, "needle first")
            ]
            old = await search_cached_text(snapshot, "LEFT", "src", "needle", leases, lease)
            assert old.searched_paths == ("src/old.py",) and old.revision == merge
            budget = await search_cached_text(
                snapshot, "RIGHT", "src", "needle", leases, lease, max_bytes=1
            )
            assert budget.truncated and budget.searched_paths == () and budget.matches == ()
            missing = await search_cached_text(snapshot, "RIGHT", "src", "absent", leases, lease)
            assert not missing.truncated and missing.matches == ()
            assert missing.searched_paths == ("src/a.py", "src/b.py")
            with pytest.raises(ValueError):
                await search_cached_text(snapshot, "RIGHT", "src/../", "needle", leases, lease)
            await request_cancellation(factory, review_id)
            with pytest.raises(CancellationRequested):
                await search_cached_text(snapshot, "RIGHT", "", "needle", leases, lease)
            with pytest.raises(CancellationRequested):
                await discover_directory(github, snapshot, "RIGHT", "", leases, lease)
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([review_id, other_id])))
        await engine.dispose()
