"""Event contract validation and outbox relay mechanics."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bookings_service.events.contracts import EventValidationError, build_event, validate_event
from bookings_service.events.outbox import OutboxRelay, enqueue
from bookings_service.models import OutboxEvent

DATA = {
    "booking_id": "11111111-1111-1111-1111-111111111111",
    "apartment_id": "22222222-2222-2222-2222-222222222222",
    "start_date": "2026-11-01",
    "end_date": "2026-11-05",
    "status": "CONFIRMED",
    "total_price": 480.0,
    "version": 1,
}


def test_build_event_produces_a_schema_valid_envelope() -> None:
    event = build_event("booking.created", DATA["booking_id"], 1, DATA)

    validate_event(event)
    assert event["schema_version"] == 1
    assert event["producer"] == "bookings-service"
    assert event["data"] == DATA


def test_validate_event_rejects_unknown_status() -> None:
    event = build_event("booking.created", DATA["booking_id"], 1, DATA)
    event["data"]["status"] = "PENDING"

    with pytest.raises(EventValidationError, match="invalid payload"):
        validate_event(event)


def test_validate_event_rejects_wrong_schema_version() -> None:
    event = build_event("booking.created", DATA["booking_id"], 1, DATA)
    event["schema_version"] = 0

    with pytest.raises(EventValidationError, match="invalid envelope"):
        validate_event(event)


def test_relay_only_publishes_unpublished_rows(session_factory: sessionmaker[Session]) -> None:
    event = build_event("booking.created", DATA["booking_id"], 1, DATA)
    with session_factory() as db:
        enqueue(db, event)
        db.commit()

    relay = OutboxRelay(session_factory, "amqp://unused")
    pending = relay.fetch_pending()
    assert [event_id for event_id, _ in pending] == [event["event_id"]]
    assert pending[0][1]["data"]["booking_id"] == DATA["booking_id"]

    relay.mark_published(event["event_id"])

    assert relay.fetch_pending() == []
    with session_factory() as db:
        row = db.scalars(select(OutboxEvent)).one()
        assert row.published_at is not None


def test_relay_prunes_only_old_published_rows(session_factory: sessionmaker[Session]) -> None:
    from datetime import datetime, timedelta, timezone

    event = build_event("booking.created", DATA["booking_id"], 1, DATA)
    old = build_event("booking.created", "old-booking", 1, DATA)
    with session_factory() as db:
        enqueue(db, event)
        enqueue(db, old)
        db.commit()
        old_row = db.get(OutboxEvent, old["event_id"])
        old_row.published_at = datetime.now(timezone.utc) - timedelta(days=30)
        db.commit()

    relay = OutboxRelay(session_factory, "amqp://unused")
    assert relay.prune_published() == 1

    with session_factory() as db:
        assert db.get(OutboxEvent, old["event_id"]) is None
        assert db.get(OutboxEvent, event["event_id"]) is not None


class FakeExchange:
    def __init__(self) -> None:
        self.message = None
        self.routing_key = None

    async def publish(self, message, routing_key: str) -> None:
        self.message = message
        self.routing_key = routing_key


def test_publish_sets_routing_key_and_metadata() -> None:
    import asyncio

    from bookings_service.events.bus import publish_event

    event = build_event("booking.created", DATA["booking_id"], 1, DATA, correlation_id="corr-1")
    exchange = FakeExchange()

    asyncio.run(publish_event(exchange, event))

    assert exchange.routing_key == "booking.created"
    assert exchange.message.message_id == event["event_id"]
    assert exchange.message.type == "booking.created"
    assert exchange.message.headers["schema_version"] == 1
    assert exchange.message.headers["correlation_id"] == "corr-1"
    assert exchange.message.headers["producer"] == "bookings-service"


def test_publish_rejects_an_invalid_event_before_touching_the_broker() -> None:
    import asyncio

    from bookings_service.events.bus import publish_event

    event = build_event("booking.created", DATA["booking_id"], 1, DATA)
    event["data"]["total_price"] = "free"
    exchange = FakeExchange()

    with pytest.raises(EventValidationError):
        asyncio.run(publish_event(exchange, event))

    assert exchange.message is None
