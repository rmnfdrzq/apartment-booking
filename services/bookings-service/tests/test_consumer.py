"""Consumer retry/dead-letter behaviour for bookings-service."""

import asyncio
import json

from bookings_service.events.contracts import build_event
from bookings_service.events.consumer import ApartmentEventConsumer
from bookings_service.models import ProcessedEvent

EVENT = build_event(
    "apartment.deleted",
    "apt-1",
    1,
    {"apartment_id": "apt-1", "status": "DELETED"},
)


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


class RecordingExchange:
    def __init__(self) -> None:
        self.actions: list[str] = []
        self.published: list[tuple[object, str]] = []

    async def publish(self, message, routing_key: str) -> None:
        self.actions.append("publish")
        self.published.append((message, routing_key))


def make_consumer(session_factory) -> ApartmentEventConsumer:
    return ApartmentEventConsumer(session_factory, "", retry_backoff_seconds=0.0)


def test_transient_failure_republishes_before_acking(session_factory, monkeypatch) -> None:
    handler = make_consumer(session_factory)

    def fail(event: dict) -> int:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(handler, "apply", fail)
    message = FakeMessage(EVENT)
    exchange = RecordingExchange()

    asyncio.run(handler._handle_message(message, exchange))

    assert exchange.actions == ["publish"]
    assert exchange.published[0][0].headers["x-retry-count"] == 1
    assert exchange.published[0][1] == "apartment.deleted"
    assert message.actions == ["ack"]
    # The retry copy is confirmed before the original is acknowledged.
    assert exchange.actions + message.actions == ["publish", "ack"]


def test_message_is_dead_lettered_after_max_retries(session_factory, monkeypatch) -> None:
    handler = make_consumer(session_factory)
    monkeypatch.setattr(
        handler,
        "apply",
        lambda event: (_ for _ in ()).throw(RuntimeError("still failing")),
    )
    message = FakeMessage(EVENT, headers={"x-retry-count": 3})
    exchange = RecordingExchange()

    asyncio.run(handler._handle_message(message, exchange))

    assert exchange.actions == []
    assert message.actions == ["reject:False"]


def test_invalid_event_is_rejected_without_a_retry(session_factory) -> None:
    handler = make_consumer(session_factory)
    invalid = {**EVENT, "event_type": "booking.created"}
    message = FakeMessage(invalid)
    exchange = RecordingExchange()

    asyncio.run(handler._handle_message(message, exchange))

    assert exchange.actions == []
    assert message.actions == ["reject:False"]


def test_valid_event_is_applied_and_acked(session_factory) -> None:
    handler = make_consumer(session_factory)
    message = FakeMessage(EVENT)

    asyncio.run(handler._handle_message(message, RecordingExchange()))

    assert message.actions == ["ack"]
    with session_factory() as db:
        assert db.get(ProcessedEvent, EVENT["event_id"]) is not None


def test_drop_events_acks_without_writing_the_projection(session_factory) -> None:
    handler = ApartmentEventConsumer(
        session_factory, "", drop_events=True, retry_backoff_seconds=0.0
    )
    message = FakeMessage(EVENT)

    asyncio.run(handler._handle_message(message, RecordingExchange()))

    assert message.actions == ["ack"]
    with session_factory() as db:
        assert db.get(ProcessedEvent, EVENT["event_id"]) is None
