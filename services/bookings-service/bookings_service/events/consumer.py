"""apartment.deleted consumer for bookings-service.

A hard-deleted apartment must not leave orphaned bookings behind. The delete
protocol already purges finished/cancelled stays and refuses to delete while a
confirmed stay is active, so this consumer is the safety net for the race
between the guard and the hard delete.
"""

from __future__ import annotations

import aio_pika
import json
import logging
from typing import Any

from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from bookings_service.events import bus
from bookings_service.events.contracts import EventValidationError, validate_event
from bookings_service.models import Booking, ProcessedEvent

logger = logging.getLogger(__name__)

QUEUE_NAME = "bookings.apartment-events"
BINDING_KEYS = ("apartment.deleted",)


class ApartmentEventConsumer:
    """Remove leftover bookings when their apartment has been hard-deleted."""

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

    def apply(self, event: dict[str, Any]) -> int:
        """Deduplicate and delete every booking for the deleted apartment."""
        with self._session_factory() as db:
            if db.get(ProcessedEvent, event["event_id"]) is not None:
                return 0
            apartment_id = str(event["data"]["apartment_id"])
            result = db.execute(delete(Booking).where(Booking.apartment_id == apartment_id))
            db.add(ProcessedEvent(event_id=str(event["event_id"])))
            db.commit()
            return int(result.rowcount or 0)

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
                                deleted = await asyncio.to_thread(self.apply, event)
                                logger.info("apartment.deleted removed %s booking(s)", deleted)
                            await message.ack()
                        except (EventValidationError, KeyError, ValueError) as exc:
                            logger.error("rejecting invalid apartment event: %s", exc)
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
                                    "apartment event failed (attempt %d/%d), retrying in %ds: %s",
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
                                logger.error("apartment event failed after %d retries, dead-lettering: %s", MAX_RETRIES, exc)
                                await message.reject(requeue=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - broker availability
                logger.warning("apartment consumer disconnected, retrying: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                if connection is not None and not connection.is_closed:
                    await connection.close()
