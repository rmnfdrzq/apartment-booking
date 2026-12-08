"""The occupancy consumer is idempotent and rejects stale or invalid events."""

from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from apartments_service.events.consumer import BookingEventConsumer
from apartments_service.events.contracts import EventValidationError, build_event, validate_event
from apartments_service.models import BookingOccupancy, BookingStatus, ProcessedEvent

BOOKING_ID = "11111111-1111-1111-1111-111111111111"
APARTMENT_ID = "22222222-2222-2222-2222-222222222222"


def data(version: int = 1, status: str = "CONFIRMED", start: str = "2026-11-01", end: str = "2026-11-05") -> dict:
    return {
        "booking_id": BOOKING_ID,
        "apartment_id": APARTMENT_ID,
        "start_date": start,
        "end_date": end,
        "status": status,
        "total_price": 480.0,
        "version": version,
    }


def consumer(session_factory: sessionmaker[Session]) -> BookingEventConsumer:
    return BookingEventConsumer(session_factory, "")


def test_created_event_populates_the_projection(session_factory: sessionmaker[Session]) -> None:
    event = build_event("booking.created", BOOKING_ID, 1, data())
    consumer(session_factory).apply(event)

    with session_factory() as db:
        row = db.get(BookingOccupancy, BOOKING_ID)
        assert row is not None
        assert row.apartment_id == APARTMENT_ID
        assert row.start_date == date(2026, 11, 1)
        assert row.end_date == date(2026, 11, 5)
        assert row.status == BookingStatus.CONFIRMED
        assert row.version == 1
        assert db.scalar(select(func.count()).select_from(ProcessedEvent)) == 1


def test_duplicate_event_is_applied_once(session_factory: sessionmaker[Session]) -> None:
    event = build_event("booking.created", BOOKING_ID, 1, data())
    handler = consumer(session_factory)
    handler.apply(event)
    handler.apply(event)

    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(BookingOccupancy)) == 1
        assert db.scalar(select(func.count()).select_from(ProcessedEvent)) == 1


def test_stale_event_does_not_overwrite_a_newer_version(session_factory: sessionmaker[Session]) -> None:
    handler = consumer(session_factory)
    handler.apply(build_event("booking.updated", BOOKING_ID, 2, data(version=2, start="2026-11-10", end="2026-11-12")))
    handler.apply(build_event("booking.updated", BOOKING_ID, 1, data(version=1)))

    with session_factory() as db:
        row = db.get(BookingOccupancy, BOOKING_ID)
        assert row.version == 2
        assert row.start_date == date(2026, 11, 10)


def test_cancelled_event_frees_the_dates(session_factory: sessionmaker[Session]) -> None:
    handler = consumer(session_factory)
    handler.apply(build_event("booking.created", BOOKING_ID, 1, data()))
    handler.apply(build_event("booking.cancelled", BOOKING_ID, 2, data(version=2, status="CANCELLED")))

    with session_factory() as db:
        assert db.get(BookingOccupancy, BOOKING_ID).status == BookingStatus.CANCELLED


def test_invalid_event_is_rejected_before_it_reaches_the_projection() -> None:
    event = build_event("booking.created", BOOKING_ID, 1, data())
    event["data"]["status"] = "PENDING"

    with pytest.raises(EventValidationError):
        validate_event(event)


def test_prune_processed_removes_only_old_ids(session_factory: sessionmaker[Session]) -> None:
    from datetime import datetime, timedelta, timezone

    handler = consumer(session_factory)
    fresh = build_event("booking.created", "fresh-booking", 1, {**data(), "booking_id": "fresh-booking"})
    old = build_event("booking.created", "old-booking", 1, {**data(), "booking_id": "old-booking"})
    handler.apply(fresh)
    handler.apply(old)

    with session_factory() as db:
        row = db.get(ProcessedEvent, old["event_id"])
        assert row is not None
        row.processed_at = datetime.now(timezone.utc) - timedelta(days=60)
        db.commit()

    assert handler.prune_processed() == 1

    with session_factory() as db:
        assert db.get(ProcessedEvent, old["event_id"]) is None
        assert db.get(ProcessedEvent, fresh["event_id"]) is not None
