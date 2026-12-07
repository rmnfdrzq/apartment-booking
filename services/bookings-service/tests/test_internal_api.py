"""Contract tests for the private bookings-service API."""

from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from bookings_service.models import Apartment, Booking, BookingStatus

HEADERS = {"X-Internal-Token": "test-internal-token"}


def add_apartment(db: Session, apartment_id: str = "apt-1") -> Apartment:
    apartment = Apartment(
        id=apartment_id,
        title="Internal Flat",
        address="Via Interna 1",
        price_per_night=100.0,
        max_guests=2,
    )
    db.add(apartment)
    db.commit()
    return apartment


def add_booking(
    db: Session,
    apartment_id: str,
    start: date,
    end: date,
    status: BookingStatus = BookingStatus.CONFIRMED,
) -> Booking:
    booking = Booking(
        apartment_id=apartment_id,
        guest_name="Ona",
        guest_email="ona@example.com",
        start_date=start,
        end_date=end,
        total_price=100.0,
        status=status,
        version=1,
    )
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return booking


def test_active_bookings_counts_only_future_confirmed_stays(
    client: TestClient, db_session: Session
) -> None:
    add_apartment(db_session)
    today = date.today()
    add_booking(db_session, "apt-1", today + timedelta(days=1), today + timedelta(days=3))
    add_booking(
        db_session,
        "apt-1",
        today + timedelta(days=5),
        today + timedelta(days=7),
        status=BookingStatus.CANCELLED,
    )
    add_booking(db_session, "apt-1", today - timedelta(days=5), today - timedelta(days=1))

    response = client.get("/internal/apartments/apt-1/active-bookings", headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["active"] == 1


def test_purge_removes_history_and_is_idempotent(client: TestClient, db_session: Session) -> None:
    add_apartment(db_session)
    today = date.today()
    add_booking(db_session, "apt-1", today - timedelta(days=3), today - timedelta(days=1))
    add_booking(db_session, "apt-1", today, today + timedelta(days=2), status=BookingStatus.CANCELLED)
    add_booking(db_session, "apt-1", today + timedelta(days=5), today + timedelta(days=7))

    first = client.delete("/internal/apartments/apt-1/bookings", headers=HEADERS)
    second = client.delete("/internal/apartments/apt-1/bookings", headers=HEADERS)

    assert first.json()["deleted"] == 2
    assert second.json()["deleted"] == 0
    assert db_session.query(Booking).count() == 1


def test_occupancy_feed_returns_projection_fields(client: TestClient, db_session: Session) -> None:
    add_apartment(db_session)
    booking = add_booking(db_session, "apt-1", date(2027, 1, 1), date(2027, 1, 5))

    response = client.get("/internal/bookings/occupancy", headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == [
        {
            "booking_id": booking.id,
            "apartment_id": "apt-1",
            "start_date": "2027-01-01",
            "end_date": "2027-01-05",
            "status": "CONFIRMED",
            "version": 1,
        }
    ]


def test_internal_endpoints_require_token(client: TestClient) -> None:
    assert client.get("/internal/apartments/apt-1/active-bookings").status_code == 401
    assert (
        client.delete(
            "/internal/apartments/apt-1/bookings",
            headers={"X-Internal-Token": "wrong"},
        ).status_code
        == 401
    )


def test_internal_paths_are_not_in_the_public_schema(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert not [path for path in paths if path.startswith("/internal")]
