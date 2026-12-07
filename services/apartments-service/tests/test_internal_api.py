"""Contract tests for the private apartments-service API."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from apartments_service.models import Apartment, ApartmentStatus

HEADERS = {"X-Internal-Token": "test-internal-token"}


def create_apartment(client: TestClient, **overrides: object) -> dict:
    payload = {
        "title": "Internal Flat",
        "address": "Via Interna 1",
        "price_per_night": 120.0,
        "max_guests": 3,
        **overrides,
    }
    response = client.post("/apartments", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_quote_returns_authoritative_price(client: TestClient) -> None:
    apartment = create_apartment(client)

    response = client.get(f"/internal/apartments/{apartment['id']}/quote", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {
        "apartment_id": apartment["id"],
        "price_per_night": 120.0,
        "max_guests": 3,
        "status": "ACTIVE",
    }


def test_quote_for_missing_apartment_returns_404(client: TestClient) -> None:
    response = client.get("/internal/apartments/missing/quote", headers=HEADERS)
    assert response.status_code == 404


def test_quote_for_deleting_apartment_returns_404(client: TestClient, db_session: Session) -> None:
    apartment = create_apartment(client)
    row = db_session.get(Apartment, apartment["id"])
    assert row is not None
    row.status = ApartmentStatus.DELETING
    db_session.commit()

    response = client.get(f"/internal/apartments/{apartment['id']}/quote", headers=HEADERS)
    assert response.status_code == 404


def test_internal_endpoint_requires_token(client: TestClient) -> None:
    apartment = create_apartment(client)

    assert client.get(f"/internal/apartments/{apartment['id']}/quote").status_code == 401
    assert (
        client.get(
            f"/internal/apartments/{apartment['id']}/quote",
            headers={"X-Internal-Token": "wrong"},
        ).status_code
        == 401
    )


def test_internal_paths_are_not_in_the_public_schema(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert not [path for path in paths if path.startswith("/internal")]
