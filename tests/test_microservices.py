"""Architecture checks for the two independently built backend services."""

import json
import re
from pathlib import Path

import yaml

from apartments_service.main import app as apartments_app
from bookings_service.main import app as bookings_app

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_SPEC = json.loads((ROOT / "docs" / "openapi.json").read_text())


def _paths(app) -> set[str]:  # type: ignore[no-untyped-def]
    return set(app.openapi()["paths"])


def test_services_own_disjoint_public_paths() -> None:
    apartments = _paths(apartments_app)
    bookings = _paths(bookings_app)

    assert apartments == {"/apartments", "/apartments/search", "/apartments/{apartment_id}", "/health"}
    assert bookings == {"/bookings", "/bookings/{booking_id}", "/bookings/{booking_id}/cancel", "/health"}
    assert apartments & bookings == {"/health"}


def test_services_together_cover_the_frozen_public_contract() -> None:
    union = _paths(apartments_app) | _paths(bookings_app)
    assert union == set(PUBLIC_SPEC["paths"])


def test_health_reports_which_service_answered() -> None:
    assert apartments_app.openapi()["info"]["title"] == "Apartment Booking API - Apartments Service"
    assert bookings_app.openapi()["info"]["title"] == "Apartment Booking API - Bookings Service"


def _gateway_routes() -> dict[str, str]:
    conf = (ROOT / "gateway" / "nginx.conf").read_text()
    routes = {}
    for prefix, body in re.findall(r"location\s+\^~\s+(\S+)\s*\{(.*?)\}", conf, re.S):
        upstream = re.search(r"proxy_pass\s+http://(\w+)", body)
        routes[prefix] = upstream.group(1) if upstream else ""
    return routes


def test_gateway_routes_each_resource_to_its_service() -> None:
    routes = _gateway_routes()
    assert routes["/apartments"] == "apartments_service"
    assert routes["/bookings"] == "bookings_service"
    assert routes["/internal"] == ""


def test_every_public_path_has_a_gateway_route() -> None:
    routes = _gateway_routes()
    for path in set(PUBLIC_SPEC["paths"]) - {"/health"}:
        assert any(path == prefix or path.startswith(prefix + "/") for prefix in routes), path


def test_compose_builds_each_service_from_its_own_context() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]

    assert services["apartments-service"]["build"] == {
        "context": ".",
        "dockerfile": "services/apartments-service/Dockerfile",
    }
    assert services["bookings-service"]["build"] == {
        "context": ".",
        "dockerfile": "services/bookings-service/Dockerfile",
    }


def test_only_the_gateway_jaeger_and_rabbitmq_ui_are_published() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    published = {name: svc["ports"] for name, svc in compose["services"].items() if svc.get("ports")}
    assert set(published) == {"gateway", "jaeger", "rabbitmq"}
    assert published["gateway"] == ["8000:80"]
    assert published["rabbitmq"] == ["15672:15672"]


def test_compose_gives_each_service_its_own_database_and_volume() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]

    apartments = services["apartments-service"]
    bookings = services["bookings-service"]

    assert "APARTMENTS_DATABASE_URL=sqlite:////app/data/apartments.db" in apartments["environment"]
    assert "BOOKINGS_DATABASE_URL=sqlite:////app/data/bookings.db" in bookings["environment"]
    assert any("apartments_data:/app/data" in volume for volume in apartments["volumes"])
    assert any("bookings_data:/app/data" in volume for volume in bookings["volumes"])
    assert set(compose["volumes"]) == {"apartments_data", "bookings_data", "rabbitmq_data"}
    assert "apartment_data" not in compose["volumes"]


def test_compose_contains_no_shared_database_reference() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    dumped = yaml.safe_dump(compose)

    assert "./services/apartments-service/apartments_service" in dumped
    assert "./services/bookings-service/bookings_service" in dumped
    assert "apartment_data" not in dumped


def test_dockerfiles_run_migrations_before_the_server() -> None:
    for service in ("apartments-service", "bookings-service"):
        dockerfile = (ROOT / "services" / service / "Dockerfile").read_text()
        assert "alembic upgrade head" in dockerfile
        assert f"COPY services/{service}/migrations/" in dockerfile
        assert "COPY contracts/events/" in dockerfile


def test_compose_runs_a_durable_rabbitmq_with_management_ui() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    rabbitmq = compose["services"]["rabbitmq"]

    assert rabbitmq["image"].startswith("rabbitmq:3-management")
    assert any("rabbitmq_data:/var/lib/rabbitmq" in volume for volume in rabbitmq["volumes"])
    for service in ("apartments-service", "bookings-service"):
        environment = compose["services"][service]["environment"]
        assert any(item.startswith("RABBITMQ_URL=amqp://") for item in environment)
        assert compose["services"][service]["depends_on"]["rabbitmq"]["condition"] == "service_healthy"
