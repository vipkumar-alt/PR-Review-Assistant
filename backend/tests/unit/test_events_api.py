"""Validate browser event cursors before attempting database access."""

from fastapi.testclient import TestClient


def test_invalid_last_event_id_is_rejected(client: TestClient) -> None:
    for cursor in (b"-1", b"9223372036854775808", b"\xb2"):
        response = client.get(
            "/api/reviews/00000000-0000-0000-0000-000000000001/events",
            headers={"Last-Event-ID": cursor},
        )
        assert response.status_code == 422
