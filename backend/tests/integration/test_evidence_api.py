"""Evidence is bounded, snapshot-pinned, integrity-checked and review-scoped."""

import hashlib
import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import delete, update

from app.db.models import RetrievedRange, Review, SourceCache
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.services.snapshots import PullRequestSnapshot, RepositorySnapshot


@pytest.mark.asyncio
async def test_evidence_scope_and_integrity(settings) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    async with await psycopg.AsyncConnection.connect(url) as connection:
        row = await (await connection.execute("SELECT current_database()")).fetchone()
        if not row or not row[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://", 1))
    factory = create_session_factory(engine)
    app = create_app(settings)
    app.state.database_engine = engine
    review_id, other_id, evidence_id = uuid4(), uuid4(), uuid4()
    repo = RepositorySnapshot(id=1, owner="a", name="b")
    snapshot = PullRequestSnapshot(
        pull_number=1,
        base_repository=repo,
        head_repository=repo,
        base_sha="a" * 40,
        merge_base_sha="b" * 40,
        head_sha="c" * 40,
        changed_files=0,
    )
    content = "outside\nfirst\nsecond\nprivate after range\n"
    digest = hashlib.sha256(content.encode()).hexdigest()
    try:
        async with factory.begin() as session:
            session.add_all(
                [
                    Review(
                        id=review_id,
                        pr_url="https://github.com/a/b/pull/1",
                        base_sha=snapshot.base_sha,
                        merge_base_sha=snapshot.merge_base_sha,
                        head_sha=snapshot.head_sha,
                        snapshot_data=snapshot.model_dump(mode="json"),
                    ),
                    Review(id=other_id, pr_url="https://github.com/a/b/pull/2"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    SourceCache(
                        review_id=review_id,
                        source_repo="1",
                        sha=snapshot.head_sha,
                        path="a.py",
                        content=content,
                        content_hash=digest,
                        byte_count=len(content.encode()),
                    ),
                    RetrievedRange(
                        id=evidence_id,
                        review_id=review_id,
                        source_repo="1",
                        revision=snapshot.head_sha,
                        path="a.py",
                        start_line=2,
                        end_line=3,
                        content_hash=digest,
                    ),
                ]
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            snapshot_response = await client.get(f"/api/reviews/{review_id}")
            assert snapshot_response.json()["evidence_ranges"][0]["id"] == str(evidence_id)
            response = await client.get(f"/api/reviews/{review_id}/evidence/{evidence_id}")
            assert response.status_code == 200
            assert response.json()["lines"] == [
                {"number": 2, "text": "first"},
                {"number": 3, "text": "second"},
            ]
            assert "outside" not in response.text and "private after range" not in response.text
            assert (
                await client.get(f"/api/reviews/{other_id}/evidence/{evidence_id}")
            ).status_code == 404
            assert (
                await client.get(f"/api/reviews/{review_id}/evidence/{uuid4()}")
            ).status_code == 404
            async with factory.begin() as session:
                await session.execute(
                    update(Review).where(Review.id == review_id).values(head_sha="d" * 40)
                )
            assert (
                await client.get(f"/api/reviews/{review_id}/evidence/{evidence_id}")
            ).status_code == 409
            async with factory.begin() as session:
                await session.execute(
                    update(Review).where(Review.id == review_id).values(head_sha=snapshot.head_sha)
                )
                await session.execute(
                    update(RetrievedRange)
                    .where(RetrievedRange.id == evidence_id)
                    .values(end_line=300)
                )
            assert (
                await client.get(f"/api/reviews/{review_id}/evidence/{evidence_id}")
            ).status_code == 409
            async with factory.begin() as session:
                await session.execute(
                    update(RetrievedRange)
                    .where(RetrievedRange.id == evidence_id)
                    .values(end_line=3, path=".env")
                )
                await session.execute(
                    update(SourceCache)
                    .where(SourceCache.review_id == review_id)
                    .values(path=".env")
                )
            assert (
                await client.get(f"/api/reviews/{review_id}/evidence/{evidence_id}")
            ).status_code == 409
            async with factory.begin() as session:
                await session.execute(
                    update(SourceCache)
                    .where(SourceCache.review_id == review_id)
                    .values(content="tampered", path="a.py")
                )
                await session.execute(
                    update(RetrievedRange)
                    .where(RetrievedRange.id == evidence_id)
                    .values(path="a.py")
                )
            assert (
                await client.get(f"/api/reviews/{review_id}/evidence/{evidence_id}")
            ).status_code == 409
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Review).where(Review.id.in_([review_id, other_id])))
        await engine.dispose()
