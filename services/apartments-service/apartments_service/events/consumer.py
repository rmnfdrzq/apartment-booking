"""booking.* projection consumer for apartments-service.

The consumer is idempotent twice over: ``processed_events`` rejects a repeated
``event_id``, and ``aggregate_version`` rejects a stale update that arrives
after a newer one.
"""

from __future__ import annotations

import aio_pika
import json
import logging
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from apartments_service.events import bus
from apartments_service.events.contracts import EventValidationError, validate_event
from apartments_service.models import BookingOccupancy, BookingStatus, ProcessedEvent

logger = logging.getLogger(__name__)

QUEUE_NAME = "apartments.booking-events"
BINDING_KEYS = ("booking.created", "booking.updated", "booking.cancelled")


class BookingEventConsumer:
    """Maintain booking_occupancy from booking.* events, exactly once by event id."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        rabbitmq_url: str,
        *,
        drop_events: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._url = rabbitmq_url
        self._drop_events = drop_events

    def apply(self, event: dict[str, Any]) -> None:
        """Deduplicate and apply one validated event inside a transaction."""
        data = event["data"]
        with self._session_factory() as db:
            if db.get(ProcessedEvent, event["event_id"]) is not None:
                return

            booking_id = str(data["booking_id"])
            incoming_version = int(data["version"])
            row = db.get(BookingOccupancy, booking_id)
            if row is None or incoming_version > row.version:
                if row is None:
                    row = BookingOccupancy(booking_id=booking_id, apartment_id="", version=0)
                row.apartment_id = str(data["apartment_id"])
                row.start_date = date.fromisoformat(str(data["start_date"]))
                row.end_date = date.fromisoformat(str(data["end_date"]))
                row.status = BookingStatus(str(data["status"]))
                row.version = incoming_version
                row.updated_at = datetime.now(timezone.utc)
                db.add(row)

            db.add(ProcessedEvent(event_id=str(event["event_id"])))
            db.commit()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            connection = None
            try:
                connection = await bus.connect(self._url)
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=50)
                _, queue = await bus.declare_consumer_topology(channel, QUEUE_NAME, BINDING_KEYS)

                async with queue.iterator() as messages:
                    async for message in messages:
                        if stop.is_set():
                            break
                        try:
                            event = json.loads(message.body)
                            validate_event(event)
                            if self._drop_events:
                                logger.warning("EVENTS_DROP enabled: discarding %s", event["event_id"])
                            else:
                                await asyncio.to_thread(self.apply, event)
                            await message.ack()
                        except (EventValidationError, KeyError, ValueError) as exc:
                            logger.error("rejecting invalid booking event: %s", exc)
                            await message.reject(requeue=False)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # pragma: no cover - DB/broker failures
                            retry_count = message.headers.get("x-retry-count", 0)
                            MAX_RETRIES = 3

                            if retry_count < MAX_RETRIES:
                                retry_count += 1
                                wait_time = 2 ** retry_count
                                logger.warning(
                                    "booking event failed (attempt %d/%d), retrying in %ds: %s",
                                    retry_count, MAX_RETRIES, wait_time, exc
                                )
                                await message.ack()
                                await asyncio.sleep(wait_time)
                                
                                # Re-publish with incremented retry count
                                new_headers = dict(message.headers)
                                new_headers["x-retry-count"] = retry_count
                                await channel.publish(
                                    aio_pika.Message(
                                        body=message.body,
                                        headers=new_headers,
                                        delivery_mode=message.delivery_mode,
                                        content_type=message.content_type,
                                        message_id=message.message_id,
                                        type=message.type,
                                    ),
                                    exchange=channel.exchange,
                                    routing_key=message.routing_key,
                                )
                            else:
                                logger.error("booking event failed after %d retries, dead-lettering: %s", MAX_RETRIES, exc)
                                await message.reject(requeue=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - broker availability
                logger.warning("booking consumer disconnected, retrying: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                if connection is not None and not connection.is_closed:
                    await connection.close()
