"""Replay dead-lettered events back onto the main exchange.

Usage::

    python scripts/replay_dlq.py [--dry-run]

The DLQ is shared by both services (``apartment-booking.dead-letter``); every
message is republished with its original routing key so the owning consumer
receives it again. The retry counter is cleared, because a replayed message
should get a full retry budget rather than be dead-lettered on its first
transient failure.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

# Import the bookings-service modules without installing the package; the
# topology constants are shared by both services.
SERVICE_DIR = Path(__file__).resolve().parent.parent / "services" / "bookings-service"
sys.path.insert(0, str(SERVICE_DIR))

import aio_pika  # noqa: E402

from bookings_service.events.bus import (  # noqa: E402
    DEAD_LETTER_EXCHANGE,
    DEAD_LETTER_QUEUE,
    EXCHANGE_NAME,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


async def replay_dlq(*, dry_run: bool = False) -> int:
    """Republish every message currently in the DLQ and return the count."""
    rabbitmq_url = os.getenv("RABBITMQ_URL", "amqp://app:app@rabbitmq:5672/")

    logger.info("Connecting to RabbitMQ at %s", rabbitmq_url)
    try:
        connection = await aio_pika.connect_robust(rabbitmq_url)
    except Exception as exc:  # pragma: no cover - depends on broker availability
        logger.error("Failed to connect to RabbitMQ: %s", exc)
        return 1

    replayed = 0
    async with connection:
        channel = await connection.channel(publisher_confirms=True)
        exchange = await channel.declare_exchange(
            EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True
        )
        # The DLQ is bound to a fanout DLX; declaring it as a consumer queue
        # with its own dead-letter exchange would create the wrong topology.
        dead_letter_exchange = await channel.declare_exchange(
            DEAD_LETTER_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
        )
        dead_letter_queue = await channel.declare_queue(DEAD_LETTER_QUEUE, durable=True)
        await dead_letter_queue.bind(dead_letter_exchange)

        while True:
            message = await dead_letter_queue.get(fail=False)
            if message is None:
                break

            routing_key = message.type or message.routing_key
            if not routing_key or routing_key == DEAD_LETTER_QUEUE:
                logger.error(
                    "Message %s has no routing key; rejecting it from the DLQ.",
                    message.message_id,
                )
                await message.reject(requeue=False)
                continue

            if dry_run:
                logger.info(
                    "[dry-run] would replay %s (type=%s, %d bytes)",
                    message.message_id,
                    routing_key,
                    len(message.body),
                )
                await message.reject(requeue=True)
                replayed += 1
                # Requeued at the tail; stop after draining what was there.
                break

            headers = dict(message.headers or {})
            headers.pop("x-retry-count", None)
            await exchange.publish(
                aio_pika.Message(
                    body=message.body,
                    content_type=message.content_type,
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    message_id=message.message_id,
                    type=message.type,
                    headers=headers,
                ),
                routing_key=routing_key,
            )
            # Acknowledge only after the publisher confirms the replay.
            await message.ack()
            replayed += 1
            logger.info("Replayed message %s to %s", message.message_id, routing_key)

    logger.info("Replayed %d message(s).", replayed)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the next message that would be replayed without publishing it.",
    )
    args = parser.parse_args()
    try:
        return asyncio.run(replay_dlq(dry_run=args.dry_run))
    except KeyboardInterrupt:  # pragma: no cover - interactive use
        logger.info("Replay stopped by user.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
