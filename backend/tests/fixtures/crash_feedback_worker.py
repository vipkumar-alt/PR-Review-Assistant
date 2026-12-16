"""Test-only worker: exit during a feedback call after saving a valid finding."""

import asyncio
import base64
import hashlib
import json
import os
import sys
from uuid import UUID

import httpx

from app.config import Settings
from app.db.session import create_engine, create_session_factory
from app.graph.contracts import CandidateFinding, EvidenceReference, ReviewOutput, SourceLocation
from app.integrations.model_provider import ModelResponse, ModelUsage
from app.services.job_leases import JobLeaseService
from app.services.review_worker import review_handlers
from app.services.worker_dispatch import dispatch_one


async def main() -> None:
    url, review_id = sys.argv[1], UUID(sys.argv[2])
    settings = Settings(
        _env_file=None,
        database_url=url.replace("postgresql://", "postgresql+psycopg://", 1),
        checkpoint_database_url=url,
        groq_api_key="test-key",
        llm_model="fake",
        frontend_origin="http://localhost:5173",
        vite_api_base_url="http://localhost:8000",
        github_token=None,
        enable_github_publish=False,
        model_context_tokens=128000,
    )
    base, merge, head, tree = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    content = b"def f():\n    return 1\n"
    blob = hashlib.sha1(
        f"blob {len(content)}\0".encode() + content, usedforsecurity=False
    ).hexdigest()
    repo = {"id": 1, "name": "b", "owner": {"login": "a"}, "private": False}

    async def fake_github(request):
        assert request.method == "GET" and request.url.host == "api.github.com"
        path = request.url.path
        if "/compare/" in path:
            return httpx.Response(
                200, json={"base_commit": {"sha": base}, "merge_base_commit": {"sha": merge}}
            )
        if path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "a.py",
                        "status": "added",
                        "sha": blob,
                        "additions": 2,
                        "deletions": 0,
                        "patch": "@@ -0,0 +1,2 @@\n+def f():\n+    return 1",
                    }
                ],
            )
        if "/git/commits/" in path:
            return httpx.Response(200, json={"sha": head, "tree": {"sha": tree}})
        if "/git/trees/" in path:
            return httpx.Response(
                200,
                json={
                    "sha": tree,
                    "truncated": False,
                    "tree": [
                        {
                            "path": "a.py",
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob,
                            "size": len(content),
                        }
                    ],
                },
            )
        if "/git/blobs/" in path:
            return httpx.Response(
                200,
                json={
                    "sha": blob,
                    "size": len(content),
                    "encoding": "base64",
                    "content": base64.b64encode(content).decode(),
                },
            )
        return httpx.Response(
            200,
            json={
                "number": 1,
                "changed_files": 1,
                "base": {"sha": base, "repo": repo},
                "head": {"sha": head, "repo": repo},
            },
        )

    class CrashModel:
        calls = 0

        async def review(self, request):
            self.calls += 1
            if self.calls == 2:
                os._exit(24)
            context = json.loads(request.messages[1].content)["captured_context"][0]
            location = SourceLocation(
                repository_id=1, revision=head, path="a.py", side="RIGHT", start_line=2, end_line=2
            )
            valid = CandidateFinding(
                category="correctness",
                severity="high",
                title="Supported finding",
                explanation="Example",
                failure_scenario="Failure",
                suggested_fix="Fix",
                confidence="medium",
                confidence_rationale="Source",
                location=location,
                evidence=(
                    EvidenceReference(source=location, content_sha256=context["content_sha256"]),
                ),
            )
            invalid = valid.model_copy(
                update={
                    "title": "Unsupported finding",
                    "evidence": (EvidenceReference(source=location, content_sha256="f" * 64),),
                }
            )
            return ModelResponse(
                output=ReviewOutput(outcome="findings", findings=(valid, invalid)),
                usage=ModelUsage(input_tokens=10, output_tokens=5, estimated=False),
            )

    engine = create_engine(settings.database_url)
    leases = JobLeaseService(create_session_factory(engine))
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_github)) as client:
        handlers = review_handlers(
            settings, create_session_factory(engine), leases, client, CrashModel()
        )

        async def handle(lease):
            if lease.review_id != review_id:
                raise AssertionError("unexpected test review")
            await handlers["start"](lease)

        await dispatch_one(
            engine,
            leases,
            {"start": handle},
            owner="feedback-crash-subprocess",
            lease_seconds=30,
            heartbeat_seconds=1,
        )
    await engine.dispose()
    raise AssertionError("worker did not reach crash point")


if __name__ == "__main__":
    asyncio.run(main())
