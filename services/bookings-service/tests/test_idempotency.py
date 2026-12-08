"""Idempotent booking creation under client retries."""

import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from bookings_service.models import Booking, IdempotencyKey
from bookings_service.schemas import BookingCreate
from bookings_service.services.booking_service import create_booking


def payload(apartment_id: str, start: str = "2026-11-01", end: str = "2026-11-05") -> dict:
    return {
        "apartment_id": apartment_id,
        "guest_name": "Elena Rossi",
        "guest_email": "elena@example.com",
        "start_date": start,
        "end_date": end,
    }


def test_same_idempotency_key_replays_the_original_response(
    client: TestClient, apartments_client
) -> None:
    apartment_id = apartments_client.add("apt-1", price=120.0)

    first = client.post(
        "/bookings",
        json=payload(apartment_id),
        headers={"Idempotency-Key": "checkout-123"},
    )
    second = client.post(
        "/bookings",
        json=payload(apartment_id),
        headers={"Idempotency-Key": "checkout-123"},
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json() == first.json()
    assert len(client.get("/bookings").json()) == 1


def test_different_idempotency_keys_create_distinct_bookings(
    client: TestClient, apartments_client
) -> None:
    apartment_id = apartments_client.add("apt-1")

    first = client.post(
        "/bookings",
        json=payload(apartment_id, "2026-11-01", "2026-11-03"),
        headers={"Idempotency-Key": "key-a"},
    )
    second = client.post(
        "/bookings",
        json=payload(apartment_id, "2026-11-03", "2026-11-05"),
        headers={"Idempotency-Key": "key-b"},
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert len(client.get("/bookings").json()) == 2


def test_concurrent_requests_with_the_same_key_create_one_booking(tmp_path) -> None:
    """Both requests pass the quote call together, then serialize on the write lock."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'bookings.db'}",
        connect_args={"check_same_thread": False},
    )
    from bookings_service.database import Base

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    barrier = threading.Barrier(2)

    class BarrieredClient:
        def get_quote(self, apartment_id: str) -> dict:
            # Both threads finish the upstream call before either takes the lock.
            barrier.wait(timeout=5)
            return {
                "apartment_id": apartment_id,
                "price_per_night": 100.0,
                "max_guests": 2,
                "status": "ACTIVE",
            }

    data = BookingCreate(
        apartment_id="apt-1",
        guest_name="Elena",
        guest_email="elena@example.com",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 5),
    )

    results: list = []
    errors: list[BaseException] = []

    def worker() -> None:
        session = Session()
        try:
            results.append(create_booking(session, data, BarrieredClient(), "same-key"))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(results) == 2
    assert results[0].id == results[1].id

    with Session() as session:
        assert session.query(Booking).count() == 1
        cached = session.get(IdempotencyKey, "same-key")
        assert cached is not None


def test_idempotency_key_is_rolled_back_with_the_booking(
    db_session: Session, apartments_client, monkeypatch
) -> None:
    """A failed insert must not leave a cached success behind."""
    from fastapi import HTTPException
    from sqlalchemy.exc import IntegrityError

    apartment_id = apartments_client.add("apt-1")
    original_commit = db_session.commit
    calls = {"count": 0}

    def failing_commit() -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise IntegrityError("INSERT INTO bookings", {}, Exception("simulated"))
        original_commit()

    monkeypatch.setattr(db_session, "commit", failing_commit)
    data = BookingCreate(
        apartment_id=apartment_id,
        guest_name="Elena",
        guest_email="elena@example.com",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 5),
    )

    with pytest.raises(HTTPException):
        create_booking(db_session, data, apartments_client, "rollback-key")

    assert db_session.get(IdempotencyKey, "rollback-key") is None


def test_expired_idempotency_keys_are_pruned_on_the_next_write(
    db_session: Session, apartments_client
) -> None:
    from datetime import datetime, timedelta, timezone

    apartment_id = apartments_client.add("apt-1")
    create_booking(
        db_session,
        BookingCreate(
            apartment_id=apartment_id,
            guest_name="Elena",
            guest_email="elena@example.com",
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 5),
        ),
        apartments_client,
        "expired-key",
    )
    expired = db_session.get(IdempotencyKey, "expired-key")
    assert expired is not None
    expired.created_at = datetime.now(timezone.utc) - timedelta(days=30)
    db_session.commit()

    create_booking(
        db_session,
        BookingCreate(
            apartment_id=apartment_id,
            guest_name="Elena",
            guest_email="elena@example.com",
            start_date=date(2026, 11, 10),
            end_date=date(2026, 11, 12),
        ),
        apartments_client,
        "fresh-key",
    )

    assert db_session.get(IdempotencyKey, "expired-key") is None
    assert db_session.get(IdempotencyKey, "fresh-key") is not None
