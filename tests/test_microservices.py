"""Tests for the backend split: apartments-service and bookings-service behind the gateway."""

import re
from collections.abc import Generator
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database import get_db
from app.main import app as monolith
from app.microservices.apartments import app as apartments_app
from app.microservices.bookings import app as bookings_app
from tests.conftest import TestingSessionLocal

ROOT = Path(__file__).resolve().parent.parent

# Deployment files are not part of the backend image; these checks run on a full checkout.
requires_deployment_files = pytest.mark.skipif(
    not (ROOT / "gateway" / "nginx.conf").is_file() or not (ROOT / "docker-compose.yml").is_file(),
    reason="gateway and compose files are not in the backend image",
)
APARTMENT = {"title": "Old Town Studio", "address": "Pilies g. 1, Vilnius", "price_per_night": 100.0, "max_guests": 2}


def _client_for(app: FastAPI) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def apartments(db_session: Session) -> Generator[TestClient, None, None]:
    yield from _client_for(apartments_app)


@pytest.fixture
def bookings(db_session: Session) -> Generator[TestClient, None, None]:
    yield from _client_for(bookings_app)


def _paths(app: FastAPI) -> set[str]:
    return set(app.openapi()["paths"])


# --- each service owns one resource ---------------------------------------------


def test_apartments_service_exposes_only_apartment_endpoints() -> None:
    assert _paths(apartments_app) == {"/apartments", "/apartments/search", "/apartments/{apartment_id}", "/health"}


def test_bookings_service_exposes_only_booking_endpoints() -> None:
    assert _paths(bookings_app) == {"/bookings", "/bookings/{booking_id}", "/bookings/{booking_id}/cancel", "/health"}


def test_services_together_cover_the_whole_api() -> None:
    """Nothing is lost by the split: the published spec (monolith) equals the union of the services."""
    assert _paths(apartments_app) | _paths(bookings_app) == _paths(monolith)


def test_health_reports_which_service_answered(apartments: TestClient, bookings: TestClient) -> None:
    assert apartments.get("/health").json()["service"] == "apartments-service"
    assert bookings.get("/health").json()["service"] == "bookings-service"


def test_services_do_not_answer_for_each_other(apartments: TestClient, bookings: TestClient) -> None:
    assert apartments.get("/bookings").status_code == 404
    assert bookings.get("/apartments").status_code == 404


# --- both services share one database ---------------------------------------------


def test_services_share_the_same_database(apartments: TestClient, bookings: TestClient) -> None:
    apartment = apartments.post("/apartments", json=APARTMENT).json()
    booking = bookings.post(
        "/bookings",
        json={
            "apartment_id": apartment["id"],
            "guest_name": "Ona",
            "guest_email": "ona@example.com",
            "start_date": "2027-06-01",
            "end_date": "2027-06-05",
        },
    )

    # bookings-service found the apartment created by apartments-service and used its price
    assert booking.status_code == 201
    assert booking.json()["total_price"] == 400.0

    # apartments-service sees the booking made through bookings-service
    search = apartments.get("/apartments/search", params={"start_date": "2027-06-01", "end_date": "2027-06-05"})
    assert search.json() == []
    assert apartments.delete(f"/apartments/{apartment['id']}").status_code == 409


def test_validation_errors_are_handled_the_same_in_each_service(apartments: TestClient, bookings: TestClient) -> None:
    assert apartments.post("/apartments", json={**APARTMENT, "price_per_night": -5}).status_code == 422
    assert bookings.post("/bookings", json={"apartment_id": "x"}).status_code == 422


# --- deployment configuration ---------------------------------------------------------


def _gateway_routes() -> dict[str, str]:
    """Map each gateway location prefix to the upstream it proxies to."""
    conf = (ROOT / "gateway" / "nginx.conf").read_text()
    routes = {}
    for prefix, body in re.findall(r"location\s+\^~\s+(\S+)\s*\{(.*?)\}", conf, re.S):
        upstream = re.search(r"proxy_pass\s+http://(\w+)", body)
        routes[prefix] = upstream.group(1) if upstream else ""
    return routes


@requires_deployment_files
def test_gateway_routes_each_resource_to_its_service() -> None:
    assert _gateway_routes() == {"/apartments": "apartments_service", "/bookings": "bookings_service"}


@requires_deployment_files
def test_every_api_path_has_a_gateway_route() -> None:
    routes = _gateway_routes()
    for path in _paths(monolith) - {"/health"}:
        assert any(path == prefix or path.startswith(prefix + "/") for prefix in routes), path


@requires_deployment_files
def test_only_the_gateway_is_published_and_services_share_the_volume() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]

    published = {name: svc["ports"] for name, svc in services.items() if svc.get("ports")}
    # Only the gateway is part of the application's public surface; Jaeger is a
    # local observability tool, exposed solely for its UI and OTLP ingestion.
    assert set(published) == {"gateway", "jaeger"}
    assert published["gateway"] == ["8000:80"]
    assert set(published["jaeger"]) == {"16686:16686", "4318:4318"}
    for name in ("apartments-service", "bookings-service"):
        assert "OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318" in services[name]["environment"]
        assert "apartment_data:/app/data" in services[name]["volumes"]
        assert "DATABASE_URL=sqlite:////app/data/apartments.db" in services[name]["environment"]
    assert "app.microservices.apartments:app" in services["apartments-service"]["command"]
    assert "app.microservices.bookings:app" in services["bookings-service"]["command"]


def test_live_reload_ping_exists_only_on_development_server() -> None:
    ping = [r for r in monolith.routes if getattr(r, "path", "") == "/dev/live-reload/ping"]
    assert ping
    for service in (apartments_app, bookings_app):
        assert not [r for r in service.routes if getattr(r, "path", "").startswith("/dev/")]
