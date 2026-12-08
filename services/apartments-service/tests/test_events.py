"""Event bus, outbox relay and consumer message handling for apartments-service."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

from apartments_service.events import bus
from apartments_service.events.contracts import build_event
from apartments_service.events.consumer import BookingEventConsumer
from apartments_service.events.outbox import OutboxRelay, enqueue
from apartments_service.models import BookingOccupancy, OutboxEvent, ProcessedEvent

BOOKING_ID = "11111111-1111-1111-1111-111111111111"
APARTMENT_ID = "22222222-2222-2222-2222-222222222222"
DATA = {
    "booking_id": BOOKING_ID,
    "apartment_id": APARTMENT_ID,
    "start_date": "2026-11-01",
    "end_date": "2026-11-05",
    "status": "CONFIRMED",
    "total_price": 480.0,
    "version": 1,
}
EVENT = build_event("booking.created", BOOKING_ID, 1, DATA)


class FakeExchange:
    def __init__(self) -> None:
        self.actions: list[str] = []
        self.published: list[tuple[object, str]] = []

    async def publish(self, message, routing_key: str) -> None:
        self.actions.append("publish")
        self.published.append((message, routing_key))


class FakeMessage:
    def __init__(self, event: dict, headers: dict | None = None) -> None:
        self.body = json.dumps(event).encode()
        self.headers = headers or {}
        self.message_id = event["event_id"]
        self.routing_key = event["event_type"]
        self.type = event["event_type"]
        self.content_type = "application/json"
        self.delivery_mode = 2
        self.actions: list[str] = []

    async def ack(self) -> None:
        self.actions.append("ack")

    async def reject(self, requeue: bool = False) -> None:
        self.actions.append(f"reject:{requeue}")


# --- bus ---------------------------------------------------------------------


def test_publish_event_is_validated_and_keyed_by_event_type() -> None:
    exchange = FakeExchange()

    asyncio.run(bus.publish_event(exchange, EVENT))

    message, routing_key = exchange.published[0]
    assert routing_key == "booking.created"
    assert message.message_id == EVENT["event_id"]
    assert message.headers["producer"] == "apartments-service"
    assert message.headers["schema_version"] == 1


def test_publish_retry_carries_the_incremented_counter() -> None:
    original = FakeMessage(EVENT)
    exchange = FakeExchange()

    asyncio.run(bus.publish_retry(exchange, original, 2))

    message, routing_key = exchange.published[0]
    assert routing_key == "booking.created"
    assert message.headers["x-retry-count"] == 2


# --- outbox ------------------------------------------------------------------


def test_outbox_relay_reads_marks_and_prunes(session_factory) -> None:
    old = build_event(
        "booking.created", "old-booking", 1, {**DATA, "booking_id": "old-booking"}
    )
    with session_factory() as db:
        enqueue(db, EVENT)
        enqueue(db, old)
        db.commit()

    relay = OutboxRelay(session_factory, "amqp://unused")
    pending = relay.fetch_pending()
    assert {event_id for event_id, _ in pending} == {EVENT["event_id"], old["event_id"]}

    relay.mark_published(EVENT["event_id"])
    assert [event_id for event_id, _ in relay.fetch_pending()] == [old["event_id"]]

    # Mark the remaining row old enough to be pruned.
    with session_factory() as db:
        row = db.get(OutboxEvent, old["event_id"])
        assert row is not None
        row.published_at = datetime.now(timezone.utc) - timedelta(days=30)
        db.commit()

    assert relay.prune_published() == 1
    with session_factory() as db:
        assert db.get(OutboxEvent, old["event_id"]) is None


# --- consumer ----------------------------------------------------------------


def make_consumer(session_factory, **kwargs) -> BookingEventConsumer:
    return BookingEventConsumer(session_factory, "", retry_backoff_seconds=0.0, **kwargs)


def test_consumer_applies_a_valid_event_and_acks(session_factory) -> None:
    handler = make_consumer(session_factory)
    message = FakeMessage(EVENT)

    asyncio.run(handler._handle_message(message, FakeExchange()))

    assert message.actions == ["ack"]
    with session_factory() as db:
        row = db.get(BookingOccupancy, BOOKING_ID)
        assert row is not None
        assert row.apartment_id == APARTMENT_ID
        assert db.get(ProcessedEvent, EVENT["event_id"]) is not None


def test_drop_events_acks_without_applying(session_factory) -> None:
    handler = make_consumer(session_factory, drop_events=True)
    message = FakeMessage(EVENT)

    asyncio.run(handler._handle_message(message, FakeExchange()))

    assert message.actions == ["ack"]
    with session_factory() as db:
        assert db.get(BookingOccupancy, BOOKING_ID) is None


def test_transient_failure_republishes_before_acking(session_factory, monkeypatch) -> None:
    handler = make_consumer(session_factory)
    monkeypatch.setattr(
        handler,
        "apply",
        lambda event: (_ for _ in ()).throw(RuntimeError("database is locked")),
    )
    message = FakeMessage(EVENT)
    exchange = FakeExchange()

    asyncio.run(handler._handle_message(message, exchange))

    assert exchange.actions == ["publish"]
    assert message.actions == ["ack"]
    assert exchange.published[0][0].headers["x-retry-count"] == 1


def test_message_is_dead_lettered_after_max_retries(session_factory, monkeypatch) -> None:
    handler = make_consumer(session_factory)
    monkeypatch.setattr(
        handler,
        "apply",
        lambda event: (_ for _ in ()).throw(RuntimeError("still failing")),
    )
    message = FakeMessage(EVENT, headers={"x-retry-count": 3})

    asyncio.run(handler._handle_message(message, FakeExchange()))

    assert message.actions == ["reject:False"]


def test_invalid_event_is_rejected(session_factory) -> None:
    handler = make_consumer(session_factory)
    invalid = {**EVENT, "event_type": "apartment.deleted"}
    message = FakeMessage(invalid)

    asyncio.run(handler._handle_message(message, FakeExchange()))

    assert message.actions == ["reject:False"]
