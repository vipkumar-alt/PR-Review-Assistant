from __future__ import annotations

from fastapi.testclient import TestClient


def test_liveness(client: TestClient) -> None:
    response = client.get("/api/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_disallowed_browser_mutation_origin_is_rejected(client: TestClient) -> None:
    response = client.post("/api/health/live", headers={"Origin": "http://example.test"})

    assert response.status_code == 403
    assert response.json() == {"detail": "untrusted request origin"}
