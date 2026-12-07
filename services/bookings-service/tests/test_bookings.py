"""Integration tests for Booking lifecycle and operations (US2)."""

import uuid
from datetime import date
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from bookings_service.models import Booking, BookingStatus


def register_apartment(
    apartments_client: Any, price: float = 100.0, apartment_id: str | None = None
) -> str:
    """Register an authoritative apartment quote in the fake dependencies."""
    return apartments_client.add(apartment_id or str(uuid.uuid4()), price=price)


def test_create_booking_success(client: TestClient, apartments_client: Any) -> None:
    """Verify that creating a booking succeeds with 201 and computes correct total price."""
    apartment_id = register_apartment(apartments_client, price=120.0)

    payload = {
        "apartment_id": apartment_id,
        "guest_name": "Elena Rossi",
        "guest_email": "elena@example.com",
        "start_date": "2026-11-01",
        "end_date": "2026-11-05",  # 4 nights
    }
    response = client.post("/bookings", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["apartment_id"] == apartment_id
    assert data["guest_name"] == "Elena Rossi"
    assert data["total_price"] == 480.0  # 4 * 120
    assert data["status"] == "CONFIRMED"
    assert "id" in data


def test_create_booking_invalid_email(client: TestClient, apartments_client: Any) -> None:
    """Verify that booking creation rejects invalid email addresses."""
    apartment_id = register_apartment(apartments_client)
    payload = {
        "apartment_id": apartment_id,
        "guest_name": "Elena Rossi",
        "guest_email": "not-an-email",
        "start_date": "2026-11-01",
        "end_date": "2026-11-05",
    }
    response = client.post("/bookings", json=payload)
    assert response.status_code == 422


def test_create_booking_whitespace_name(client: TestClient, apartments_client: Any) -> None:
    """Verify that whitespace-only guest names are rejected."""
    apartment_id = register_apartment(apartments_client)
    payload = {
        "apartment_id": apartment_id,
        "guest_name": "   ",
        "guest_email": "elena@example.com",
        "start_date": "2026-11-01",
        "end_date": "2026-11-05",
    }
    response = client.post("/bookings", json=payload)
    assert response.status_code == 422


def test_create_booking_nonexistent_apartment(client: TestClient) -> None:
    """Verify that booking a non-existent apartment returns 404."""
    payload = {
        "apartment_id": "non-existent-id",
        "guest_name": "Ghost",
        "guest_email": "ghost@example.com",
        "start_date": "2026-11-01",
        "end_date": "2026-11-05",
    }
    response = client.post("/bookings", json=payload)
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_create_booking_fails_closed_when_apartments_service_is_down(
    client: TestClient, apartments_client: Any
) -> None:
    """No booking may be written when the authoritative catalog cannot be consulted."""
    apartments_client.unavailable = True
    payload = {
        "apartment_id": "any-id",
        "guest_name": "Elena",
        "guest_email": "elena@example.com",
        "start_date": "2026-11-01",
        "end_date": "2026-11-05",
    }

    response = client.post("/bookings", json=payload)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"


def test_create_booking_invalid_dates(client: TestClient, apartments_client: Any) -> None:
    """Verify that booking with start_date >= end_date returns 422."""
    apartment_id = register_apartment(apartments_client)
    payload = {
        "apartment_id": apartment_id,
        "guest_name": "Elena",
        "guest_email": "elena@example.com",
        "start_date": "2026-11-05",
        "end_date": "2026-11-05",  # 0 nights
    }
    response = client.post("/bookings", json=payload)
    assert response.status_code == 422


def test_get_booking_by_id(client: TestClient, apartments_client: Any) -> None:
    """Verify fetching a booking by ID."""
    apartment_id = register_apartment(apartments_client)
    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apartment_id,
            "guest_name": "Marco",
            "guest_email": "marco@example.com",
            "start_date": "2026-12-01",
            "end_date": "2026-12-04",
        },
    )
    booking_id = create_resp.json()["id"]

    get_resp = client.get(f"/bookings/{booking_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == booking_id

    # Non-existent ID
    assert client.get("/bookings/unknown-id").status_code == 404


def test_list_bookings_and_pagination(client: TestClient, apartments_client: Any) -> None:
    """Verify listing bookings with pagination and apartment filtering."""
    apt1 = register_apartment(apartments_client)
    register_apartment(apartments_client)

    for i in range(5):
        client.post(
            "/bookings",
            json={
                "apartment_id": apt1,
                "guest_name": f"Guest {i}",
                "guest_email": f"g{i}@example.com",
                "start_date": f"2026-11-0{i+1}",
                "end_date": f"2026-11-0{i+2}",
            },
        )

    # Test limit and offset
    resp_page1 = client.get("/bookings?limit=2&offset=0")
    assert resp_page1.status_code == 200
    assert len(resp_page1.json()) == 2

    resp_page2 = client.get("/bookings?limit=2&offset=2")
    assert resp_page2.status_code == 200
    assert len(resp_page2.json()) == 2
    assert resp_page1.json() != resp_page2.json()

    # Filter by apartment
    filtered_resp = client.get(f"/bookings?apartment_id={apt1}")
    assert len(filtered_resp.json()) == 5


def test_update_booking_dates_and_recalculate_price(client: TestClient, apartments_client: Any) -> None:
    """Verify updating dates recalculates price properly."""
    apartment_id = register_apartment(apartments_client, price=100.0)
    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apartment_id,
            "guest_name": "Elena",
            "guest_email": "elena@example.com",
            "start_date": "2026-11-01",
            "end_date": "2026-11-03",  # 2 nights = 200
        },
    )
    booking_id = create_resp.json()["id"]
    assert create_resp.json()["total_price"] == 200.0

    # Extend to 4 nights
    update_resp = client.put(
        f"/bookings/{booking_id}",
        json={"end_date": "2026-11-05"},
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["total_price"] == 400.0
    assert update_resp.json()["end_date"] == "2026-11-05"


def test_update_booking_transfer_apartment(client: TestClient, apartments_client: Any) -> None:
    """Verify moving a booking to another apartment updates apartment_id and recalculates total_price."""
    apt1 = register_apartment(apartments_client, price=50.0)
    apt2 = register_apartment(apartments_client, price=200.0)

    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apt1,
            "guest_name": "Elena",
            "guest_email": "elena@example.com",
            "start_date": "2026-11-01",
            "end_date": "2026-11-04",  # 3 nights = 150
        },
    )
    booking_id = create_resp.json()["id"]
    assert create_resp.json()["total_price"] == 150.0

    # Transfer to apt2
    update_resp = client.put(
        f"/bookings/{booking_id}",
        json={"apartment_id": apt2},
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["apartment_id"] == apt2
    assert update_resp.json()["total_price"] == 600.0  # 3 * 200


def test_update_booking_guest_info_only(client: TestClient, apartments_client: Any) -> None:
    """Verify updating guest name and email without altering dates."""
    apartment_id = register_apartment(apartments_client)
    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apartment_id,
            "guest_name": "Elena",
            "guest_email": "elena@example.com",
            "start_date": "2026-11-01",
            "end_date": "2026-11-05",
        },
    )
    booking_id = create_resp.json()["id"]

    update_resp = client.put(
        f"/bookings/{booking_id}",
        json={"guest_name": "Elena Rossi Updated", "guest_email": "new.email@example.com"},
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["guest_name"] == "Elena Rossi Updated"
    assert update_resp.json()["guest_email"] == "new.email@example.com"
    assert update_resp.json()["total_price"] == create_resp.json()["total_price"]


def test_update_booking_errors(client: TestClient, apartments_client: Any) -> None:
    """Verify error handling on booking update: 404, 400 on invalid dates."""
    apartment_id = register_apartment(apartments_client)
    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apartment_id,
            "guest_name": "Elena",
            "guest_email": "elena@example.com",
            "start_date": "2026-11-01",
            "end_date": "2026-11-05",
        },
    )
    booking_id = create_resp.json()["id"]

    # 1. Update non-existent booking
    assert client.put("/bookings/non-existent-id", json={"guest_name": "New"}).status_code == 404

    # 2. Transfer to non-existent apartment
    resp = client.put(f"/bookings/{booking_id}", json={"apartment_id": "unknown-apt"})
    assert resp.status_code == 404

    # 3. Invalid date order where new start_date is after existing end_date
    resp = client.put(f"/bookings/{booking_id}", json={"start_date": "2026-11-10"})
    assert resp.status_code == 400


def test_cannot_update_cancelled_booking(client: TestClient, apartments_client: Any) -> None:
    """Verify that updating a cancelled booking is rejected with 400 Bad Request."""
    apartment_id = register_apartment(apartments_client)
    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apartment_id,
            "guest_name": "Elena",
            "guest_email": "elena@example.com",
            "start_date": "2026-11-01",
            "end_date": "2026-11-05",
        },
    )
    booking_id = create_resp.json()["id"]

    # Cancel booking
    client.post(f"/bookings/{booking_id}/cancel")

    # Attempt update on cancelled booking
    update_resp = client.put(f"/bookings/{booking_id}", json={"guest_name": "Attempt"})
    assert update_resp.status_code == 400
    assert "cannot modify a cancelled booking" in update_resp.json()["detail"].lower()


def test_cancel_booking(client: TestClient, apartments_client: Any) -> None:
    """Verify cancelling a booking marks status as CANCELLED and is idempotent."""
    apartment_id = register_apartment(apartments_client)
    create_resp = client.post(
        "/bookings",
        json={
            "apartment_id": apartment_id,
            "guest_name": "Elena",
            "guest_email": "elena@example.com",
            "start_date": "2026-11-01",
            "end_date": "2026-11-05",
        },
    )
    booking_id = create_resp.json()["id"]

    cancel_resp = client.post(f"/bookings/{booking_id}/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "CANCELLED"

    # Idempotent re-cancel returns 200
    recancel_resp = client.post(f"/bookings/{booking_id}/cancel")
    assert recancel_resp.status_code == 200

    # Non-existent booking cancel returns 404
    assert client.post("/bookings/unknown-id/cancel").status_code == 404


def test_bookings_outlive_the_apartment_row(db_session: Session) -> None:
    """The service stores an opaque id, so it never depends on a local apartments table."""
    booking = Booking(
        apartment_id="opaque-remote-id",
        guest_name="Elena",
        guest_email="elena@example.com",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 5),
        total_price=400.0,
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.commit()

    assert db_session.get(Booking, booking.id) is not None
