"""Ground findings against renamed and deleted old-side files and fork snapshots."""

import base64
import hashlib
import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete

from app.db.models import Job, RetrievedRange, Review, SourceCache
from app.db.session import create_engine, create_session_factory
from app.graph.contracts import CandidateFinding, EvidenceReference, ReviewOutput, SourceLocation
from app.services.cancellation import CancellationRequested, request_cancellation
from app.services.changed_files import ChangedFile
from app.services.finding_validation import validate_candidates
from app.services.github import GitHubReadClient
from app.services.job_leases import JobLeaseService
from app.services.review_acquisition import persist_review_inputs
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot
from app.services.source_cache import SourceReader


def git_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["renamed", "removed"])
async def test_old_side_rename_deletion_and_review_isolation(status: str) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        row = await (await conn.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    leases = JobLeaseService(factory)
    review_id, other_id = uuid4(), uuid4()
    base, merge, head = "a" * 40, "b" * 40, "c" * 40
    old_tree, new_tree = "d" * 40, "e" * 40
    old, new = b"old = 1\n", b"new = 2\n"
    old_sha, new_sha = git_sha(old), git_sha(new)
    upstream = RepositorySnapshot(id=1, owner="upstream", name="project")
    fork = RepositorySnapshot(id=2, owner="fork", name="project")
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=upstream,
        head_repository=fork,
        base_sha=base,
        merge_base_sha=merge,
        head_sha=head,
        changed_files=1,
    )
    file = ChangedFile(
        filename="new.py" if status == "renamed" else "old.py",
        status=status,
        previous_filename="old.py" if status == "renamed" else None,
        sha=new_sha if status == "renamed" else old_sha,
        additions=1 if status == "renamed" else 0,
        deletions=1,
        patch="@@ -1 +1 @@\n-old = 1\n+new = 2"
        if status == "renamed"
        else "@@ -1 +0,0 @@\n-old = 1",
    )
    requests: list[str] = []

    async def fake(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        kind, sha = request.url.path.split("/")[-2:]
        if kind == "commits":
            return httpx.Response(
                200, json={"sha": sha, "tree": {"sha": old_tree if sha == merge else new_tree}}
            )
        if kind == "trees":
            is_old = sha == old_tree
            data = old if is_old else new
            return httpx.Response(
                200,
                json={
                    "sha": sha,
                    "truncated": False,
                    "tree": [
                        {
                            "path": "old.py" if is_old else "new.py",
                            "type": "blob",
                            "mode": "100644",
                            "sha": old_sha if is_old else new_sha,
                            "size": len(data),
                        }
                    ],
                },
            )
        data = old if sha == old_sha else new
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
            session.add_all(
                [
                    Review(id=review_id, pr_url="https://github.com/upstream/project/pull/1"),
                    Review(id=other_id, pr_url="https://github.com/upstream/project/pull/2"),
                ]
            )
            await session.flush()
            session.add(Job(review_id=review_id, kind="start", status="queued", action_key="start"))
            content = "private to another review\n"
            digest = hashlib.sha256(content.encode()).hexdigest()
            session.add(
                SourceCache(
                    review_id=other_id,
                    source_repo="1",
                    sha=merge,
                    path="other.py",
                    content=content,
                    content_hash=digest,
                    byte_count=len(content.encode()),
                )
            )
            session.add(
                RetrievedRange(
                    review_id=other_id,
                    source_repo="1",
                    revision=merge,
                    path="other.py",
                    start_line=1,
                    end_line=1,
                    content_hash=digest,
                )
            )
        lease = await leases.claim("finding-sides", 60)
        assert lease is not None and lease.review_id == review_id
        await persist_review_inputs(leases, lease, snapshot, (file,))
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            reader = SourceReader(
                GitHubReadClient(client),
                snapshot,
                (file,),
                leases,
                lease,
                max_file_bytes=100,
                max_context_bytes=200,
                max_context_files=2,
            )
            old_evidence = await reader.read(file, "LEFT", start_line=1, end_line=1)
            assert old_evidence.evidence is not None
            if status == "renamed":
                new_evidence = await reader.read(file, "RIGHT", start_line=1, end_line=1)
                assert new_evidence.evidence is not None
        old_location = SourceLocation(
            repository_id=1, revision=merge, path="old.py", side="LEFT", start_line=1, end_line=1
        )
        finding = CandidateFinding(
            category="correctness",
            severity="medium",
            title="Deleted logic",
            explanation="Behavior changes",
            failure_scenario="The old behavior fails",
            suggested_fix="Restore behavior",
            confidence="medium",
            confidence_rationale="Diff evidence",
            location=old_location,
            evidence=(
                EvidenceReference(
                    source=old_location, content_sha256=old_evidence.evidence.content_sha256
                ),
            ),
        )
        cross_review = finding.model_copy(
            update={
                "evidence": (
                    EvidenceReference(
                        source=old_location.model_copy(update={"path": "other.py"}),
                        content_sha256=digest,
                    ),
                )
            }
        )
        wrong_repo = finding.model_copy(
            update={"location": old_location.model_copy(update={"repository_id": 2})}
        )
        report = await validate_candidates(
            ReviewOutput(outcome="findings", findings=(finding, cross_review, wrong_repo)),
            leases,
            lease,
        )
        assert len(report.accepted) == 1
        assert [item.reason for item in report.rejected] == ["evidence", "location"]
        assert all(url.startswith("https://api.github.com/repos/") for url in requests)
        assert any("/repos/upstream/project/git/commits/" + merge in item for item in requests)
        if status == "renamed":
            assert any("/repos/fork/project/git/commits/" + head in item for item in requests)
        assert await request_cancellation(factory, review_id)
        with pytest.raises(CancellationRequested):
            await validate_candidates(
                ReviewOutput(outcome="findings", findings=(finding,)), leases, lease
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([review_id, other_id])))
        await engine.dispose()
