"""Health endpoint tests for bookings-service."""

from fastapi.testclient import TestClient


def test_health_check_returns_200(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["service"] == "bookings-service"
    assert "app" in data
    assert "version" in data


def test_ready_check_reports_the_database(client: TestClient) -> None:
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "service": "bookings-service"}


def test_ready_check_returns_503_when_the_database_is_unreachable(
    client: TestClient, monkeypatch
) -> None:
    from bookings_service import app_factory

    def unavailable():
        raise RuntimeError("database is down")

    monkeypatch.setattr(app_factory.engine, "connect", unavailable)

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "service": "bookings-service",
    }
