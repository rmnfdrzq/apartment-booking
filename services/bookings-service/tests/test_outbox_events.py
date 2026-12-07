"""The outbox must receive every booking lifecycle event in the same transaction."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from bookings_service.models import OutboxEvent
from bookings_service.services import booking_service

PAYLOAD = {
    "guest_name": "Elena Rossi",
    "guest_email": "elena@example.com",
    "start_date": "2026-11-01",
    "end_date": "2026-11-05",
}


def _register(apartments_client: Any, price: float = 120.0) -> str:
    return apartments_client.add("apt-1", price=price)


def _events(db: Session) -> list[OutboxEvent]:
    return list(db.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at)).all())


def test_create_booking_writes_created_event(client: TestClient, apartments_client: Any, db_session: Session) -> None:
    apartment_id = _register(apartments_client)

    response = client.post("/bookings", json={**PAYLOAD, "apartment_id": apartment_id})

    assert response.status_code == 201
    events = _events(db_session)
    assert [event.event_type for event in events] == ["booking.created"]
    event = json.loads(events[0].payload)
    assert event["schema_version"] == 1
    assert event["producer"] == "bookings-service"
    assert event["aggregate_id"] == response.json()["id"]
    assert event["aggregate_version"] == 1
    assert event["data"] == {
        "booking_id": response.json()["id"],
        "apartment_id": apartment_id,
        "start_date": "2026-11-01",
        "end_date": "2026-11-05",
        "status": "CONFIRMED",
        "total_price": 480.0,
        "version": 1,
    }
    assert events[0].published_at is None


def test_update_and_cancel_emit_versioned_events(
    client: TestClient, apartments_client: Any, db_session: Session
) -> None:
    apartment_id = _register(apartments_client)
    booking_id = client.post("/bookings", json={**PAYLOAD, "apartment_id": apartment_id}).json()["id"]

    client.put(f"/bookings/{booking_id}", json={"start_date": "2026-11-02"})
    client.post(f"/bookings/{booking_id}/cancel")

    events = [json.loads(event.payload) for event in _events(db_session)]
    assert [event["event_type"] for event in events] == [
        "booking.created",
        "booking.updated",
        "booking.cancelled",
    ]
    assert [event["aggregate_version"] for event in events] == [1, 2, 3]
    assert events[-1]["data"]["status"] == "CANCELLED"


def test_rejected_booking_leaves_no_event(
    client: TestClient, apartments_client: Any, db_session: Session
) -> None:
    apartment_id = _register(apartments_client)
    assert client.post("/bookings", json={**PAYLOAD, "apartment_id": apartment_id}).status_code == 201
    assert len(_events(db_session)) == 1

    conflict = client.post("/bookings", json={**PAYLOAD, "apartment_id": apartment_id})

    assert conflict.status_code == 409
    assert len(_events(db_session)) == 1


def test_failed_commit_rolls_back_the_booking_and_its_event(
    db_session: Session, apartments_client: Any, monkeypatch
) -> None:
    """The outbox row lives in the business transaction, so a rollback removes both."""
    from fastapi import HTTPException
    from sqlalchemy.exc import IntegrityError

    from bookings_service.models import Booking
    from bookings_service.schemas import BookingCreate

    apartment_id = _register(apartments_client)
    original_commit = db_session.commit
    calls = {"count": 0}

    def failing_commit() -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise IntegrityError("INSERT INTO bookings", {}, Exception("simulated"))
        original_commit()

    monkeypatch.setattr(db_session, "commit", failing_commit)

    with pytest.raises(HTTPException) as exc_info:
        booking_service.create_booking(
            db_session, BookingCreate(**PAYLOAD, apartment_id=apartment_id), apartments_client
        )

    assert exc_info.value.status_code == 409
    assert _events(db_session) == []
    assert db_session.query(Booking).count() == 0
