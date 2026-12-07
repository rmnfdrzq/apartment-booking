"""Health endpoint tests for apartments-service."""

from fastapi.testclient import TestClient


def test_health_check_returns_200(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["service"] == "apartments-service"
    assert "app" in data
    assert "version" in data
