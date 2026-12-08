"""RabbitMQ topology and publishing helpers for apartments-service."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from aio_pika.abc import (
    AbstractChannel,
    AbstractExchange,
    AbstractIncomingMessage,
    AbstractQueue,
    AbstractRobustConnection,
)

from apartments_service.events.contracts import validate_event

EXCHANGE_NAME = "apartment-booking"
DEAD_LETTER_EXCHANGE = "apartment-booking.dlx"
DEAD_LETTER_QUEUE = "apartment-booking.dead-letter"


async def connect(url: str) -> AbstractRobustConnection:
    """Open a robust connection so broker restarts are retried automatically."""
    return await aio_pika.connect_robust(url)


async def declare_consumer_topology(
    channel: AbstractChannel,
    queue_name: str,
    binding_keys: Sequence[str],
) -> tuple[AbstractExchange, AbstractQueue]:
    """Create the durable exchange, queue, DLX and bindings used by consumers."""
    exchange = await channel.declare_exchange(EXCHANGE_NAME, ExchangeType.TOPIC, durable=True)
    dead_letter_exchange = await channel.declare_exchange(
        DEAD_LETTER_EXCHANGE, ExchangeType.FANOUT, durable=True
    )
    dead_letter_queue = await channel.declare_queue(DEAD_LETTER_QUEUE, durable=True)
    await dead_letter_queue.bind(dead_letter_exchange)

    queue = await channel.declare_queue(
        queue_name,
        durable=True,
        arguments={"x-dead-letter-exchange": DEAD_LETTER_EXCHANGE},
    )
    for key in binding_keys:
        await queue.bind(exchange, routing_key=key)
    return exchange, queue


async def declare_publisher(channel: AbstractChannel) -> AbstractExchange:
    """Declare the shared topic exchange for publishing."""
    return await channel.declare_exchange(EXCHANGE_NAME, ExchangeType.TOPIC, durable=True)


async def publish_event(exchange: AbstractExchange, event: Mapping[str, Any]) -> None:
    """Validate and publish one persistent event, keyed by its event type."""
    validate_event(event)
    headers = {
        "schema_version": int(event["schema_version"]),
        "producer": str(event["producer"]),
    }
    if event.get("correlation_id"):
        headers["correlation_id"] = str(event["correlation_id"])
    if event.get("traceparent"):
        headers["traceparent"] = str(event["traceparent"])
    await exchange.publish(
        Message(
            body=json.dumps(event, separators=(",", ":")).encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
            message_id=str(event["event_id"]),
            type=str(event["event_type"]),
            headers=headers,
        ),
        routing_key=str(event["event_type"]),
    )


async def publish_retry(
    exchange: AbstractExchange,
    message: AbstractIncomingMessage,
    retry_count: int,
) -> None:
    """Republish a failed delivery with an incremented retry counter.

    The caller must acknowledge the original message only after this coroutine
    returns, so an interrupted retry is redelivered instead of being lost.
    """
    headers = dict(message.headers or {})
    headers["x-retry-count"] = retry_count
    await exchange.publish(
        Message(
            body=message.body,
            headers=headers,
            delivery_mode=message.delivery_mode,
            content_type=message.content_type,
            message_id=message.message_id,
            type=message.type,
        ),
        routing_key=message.routing_key or message.type,
    )
