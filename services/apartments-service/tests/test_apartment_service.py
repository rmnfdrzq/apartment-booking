"""Unit tests for the apartment service layer (US1)."""

from datetime import date
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from apartments_service.models import Apartment, BookingOccupancy, OutboxEvent
from apartments_service.schemas import ApartmentCreate, ApartmentUpdate
from apartments_service.services import apartment_service

TODAY = date(2026, 10, 12)


def make_apartment(db: Session, title: str = "Riverside Loft", price: float = 90.0) -> Apartment:
    return apartment_service.create_apartment(
        db,
        ApartmentCreate(
            title=title,
            description="Two rooms by the river",
            address="Upės g. 5, Vilnius",
            price_per_night=price,
            max_guests=3,
        ),
    )


# --- create / read -----------------------------------------------------------


def test_create_apartment_persists_all_fields(db_session: Session) -> None:
    apt = make_apartment(db_session)

    assert apt.id
    assert apt.created_at is not None
    stored = db_session.get(Apartment, apt.id)
    assert stored is not None
    assert (stored.title, stored.address, stored.price_per_night, stored.max_guests) == (
        "Riverside Loft",
        "Upės g. 5, Vilnius",
        90.0,
        3,
    )


def test_get_apartment_by_id_returns_none_when_missing(db_session: Session) -> None:
    assert apartment_service.get_apartment_by_id(db_session, "does-not-exist") is None


def test_get_apartment_by_id_returns_apartment(db_session: Session) -> None:
    apt = make_apartment(db_session)
    found = apartment_service.get_apartment_by_id(db_session, apt.id)
    assert found is not None
    assert found.id == apt.id


def test_get_apartments_empty(db_session: Session) -> None:
    assert apartment_service.get_apartments(db_session) == []


def test_get_apartments_paginates_in_creation_order(db_session: Session) -> None:
    created = [make_apartment(db_session, title=f"Apartment {i}") for i in range(5)]
    expected_order = sorted(created, key=lambda a: (a.created_at, a.id))

    first_page = apartment_service.get_apartments(db_session, limit=2, offset=0)
    second_page = apartment_service.get_apartments(db_session, limit=2, offset=2)
    last_page = apartment_service.get_apartments(db_session, limit=2, offset=4)

    assert [a.id for a in first_page + second_page + last_page] == [a.id for a in expected_order]
    assert len(last_page) == 1


# --- update ------------------------------------------------------------------


def test_update_apartment_changes_only_sent_fields(db_session: Session) -> None:
    apt = make_apartment(db_session)

    updated = apartment_service.update_apartment(
        db_session, apt.id, ApartmentUpdate(title="Renovated Loft", price_per_night=110.0)
    )

    assert updated.title == "Renovated Loft"
    assert updated.price_per_night == 110.0
    assert updated.address == "Upės g. 5, Vilnius"
    assert updated.description == "Two rooms by the river"
    assert updated.max_guests == 3


def test_update_apartment_can_clear_description(db_session: Session) -> None:
    apt = make_apartment(db_session)
    updated = apartment_service.update_apartment(db_session, apt.id, ApartmentUpdate(description=None))
    assert updated.description is None


def test_update_apartment_with_empty_payload_is_noop(db_session: Session) -> None:
    apt = make_apartment(db_session)
    updated = apartment_service.update_apartment(db_session, apt.id, ApartmentUpdate())
    assert updated.title == "Riverside Loft"


def test_update_apartment_missing_raises_404(db_session: Session) -> None:
    with pytest.raises(HTTPException) as exc_info:
        apartment_service.update_apartment(db_session, "missing", ApartmentUpdate(title="X"))
    assert exc_info.value.status_code == 404


# --- delete ------------------------------------------------------------------


def test_delete_apartment_without_bookings(db_session: Session, bookings_client: Any) -> None:
    apt = make_apartment(db_session)
    apt_id = apt.id

    apartment_service.delete_apartment(db_session, apt_id, bookings_client, today=TODAY)

    assert apartment_service.get_apartment_by_id(db_session, apt_id) is None
    assert apt_id in bookings_client.purged


def test_delete_apartment_missing_raises_404(db_session: Session, bookings_client: Any) -> None:
    with pytest.raises(HTTPException) as exc_info:
        apartment_service.delete_apartment(db_session, "missing", bookings_client, today=TODAY)
    assert exc_info.value.status_code == 404


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (date(2026, 11, 1), date(2026, 11, 5)),  # upcoming stay
        (date(2026, 10, 10), date(2026, 10, 14)),  # guest is staying right now
        (date(2026, 10, 11), date(2026, 10, 13)),  # checks out tomorrow
    ],
)
def test_delete_apartment_with_active_booking_raises_409(
    db_session: Session, bookings_client: Any, start: date, end: date
) -> None:
    apt = make_apartment(db_session)
    bookings_client.add_booking(apt.id, start, end)

    with pytest.raises(HTTPException) as exc_info:
        apartment_service.delete_apartment(db_session, apt.id, bookings_client, today=TODAY)

    assert exc_info.value.status_code == 409
    assert db_session.get(Apartment, apt.id) is not None
    assert bookings_client.purged == []


def test_delete_apartment_purges_cancelled_and_finished_bookings(
    db_session: Session, bookings_client: Any
) -> None:
    apt = make_apartment(db_session)
    other = make_apartment(db_session, title="Other")
    bookings_client.add_booking(apt.id, date(2026, 12, 1), date(2026, 12, 5), status="CANCELLED")
    bookings_client.add_booking(apt.id, date(2026, 9, 1), date(2026, 9, 5))  # finished
    bookings_client.add_booking(apt.id, date(2026, 10, 8), date(2026, 10, 12))  # checked out today
    bookings_client.add_booking(other.id, date(2026, 11, 1), date(2026, 11, 5))
    apt_id = apt.id

    apartment_service.delete_apartment(db_session, apt_id, bookings_client, today=TODAY)

    assert db_session.get(Apartment, apt_id) is None
    assert [row["apartment_id"] for row in bookings_client.rows] == [other.id]


def test_delete_apartment_defaults_to_current_date(db_session: Session, bookings_client: Any) -> None:
    apt = make_apartment(db_session)
    bookings_client.add_booking(apt.id, date(2000, 1, 1), date(2000, 1, 3))  # long finished
    apt_id = apt.id

    apartment_service.delete_apartment(db_session, apt_id, bookings_client)

    assert db_session.get(Apartment, apt_id) is None


def test_delete_apartment_emits_deleted_event_and_clears_its_projection(
    db_session: Session, bookings_client: Any, occupancy: Any
) -> None:
    apt = make_apartment(db_session)
    booking_id = occupancy.add_booking(apt.id, date(2026, 1, 1), date(2026, 1, 2), status="CANCELLED")

    apartment_service.delete_apartment(db_session, apt.id, bookings_client, today=TODAY)

    events = list(db_session.query(OutboxEvent).all())
    assert [event.event_type for event in events] == ["apartment.deleted"]
    assert events[0].aggregate_id == apt.id
    assert db_session.get(BookingOccupancy, booking_id) is None


def test_rejected_delete_leaves_no_event(db_session: Session, bookings_client: Any) -> None:
    apt = make_apartment(db_session)
    bookings_client.add_booking(apt.id, TODAY, date(2027, 1, 1))

    with pytest.raises(HTTPException) as exc_info:
        apartment_service.delete_apartment(db_session, apt.id, bookings_client, today=TODAY)

    assert exc_info.value.status_code == 409
    assert db_session.query(OutboxEvent).count() == 0


def test_delete_apartment_fails_closed_when_bookings_service_is_down(
    db_session: Session, bookings_client: Any
) -> None:
    apt = make_apartment(db_session)
    bookings_client.unavailable = True

    with pytest.raises(HTTPException) as exc_info:
        apartment_service.delete_apartment(db_session, apt.id, bookings_client, today=TODAY)

    assert exc_info.value.status_code == 503
    assert db_session.get(Apartment, apt.id) is not None
