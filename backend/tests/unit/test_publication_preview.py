"""Formatting preview is deterministic, bounded and contains no write calls."""

from uuid import uuid4

import pytest

from app.graph.contracts import CandidateFinding, EvidenceReference, SourceLocation
from app.services.publication_preview import PreviewConflict, build_comment_payload


def finding(side: str, *, start: int, end: int) -> CandidateFinding:
    location = SourceLocation(
        repository_id=1, revision="a" * 40, path="a.py", side=side, start_line=start, end_line=end
    )
    return CandidateFinding(
        category="correctness",
        severity="high",
        title="<script> @team",
        explanation="Description",
        failure_scenario="Failure",
        suggested_fix="Fix",
        confidence="medium",
        confidence_rationale="Source",
        location=location,
        evidence=(EvidenceReference(source=location, content_sha256="b" * 64),),
    )


def test_comment_payload_maps_sides_and_escapes_text() -> None:
    review_id, preview_id = uuid4(), uuid4()
    items = (finding("RIGHT", start=2, end=3), finding("LEFT", start=7, end=7))
    payload = build_comment_payload(review_id, preview_id, "c" * 40, items)
    assert payload == build_comment_payload(review_id, preview_id, "c" * 40, items)
    assert payload["event"] == "COMMENT" and payload["commit_id"] == "c" * 40
    assert len(payload["comments"]) == 1
    comment = payload["comments"][0]
    assert (comment["line"], comment["side"], comment["start_line"], comment["start_side"]) == (
        3,
        "RIGHT",
        2,
        "RIGHT",
    )
    assert "<script>" not in comment["body"] and "@team" not in comment["body"]
    assert "old side, lines 7–7" in payload["body"]
    assert str(review_id) in payload["body"] and str(preview_id) in payload["body"]
    with pytest.raises(PreviewConflict):
        build_comment_payload(review_id, preview_id, "c" * 40, ())


def test_publish_decision_route_stays_disabled_by_default(client) -> None:
    review_id = uuid4()
    preview_id = uuid4()
    response = client.post(
        f"/api/reviews/{review_id}/decision/publish",
        json={
            "action": "publish",
            "draft_revision": 1,
            "finding_ids": ["one"],
            "idempotency_key": "publish-one",
            "preview_id": str(preview_id),
            "confirmation_sha256": "a" * 64,
            "confirmed": True,
        },
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "publication is not available"
