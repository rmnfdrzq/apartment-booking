"""apartment.deleted consumer for bookings-service.

A hard-deleted apartment must not leave orphaned bookings behind. The delete
protocol already purges finished/cancelled stays and refuses to delete while a
confirmed stay is active, so this consumer is the safety net for the race
between the guard and the hard delete.

Delivery is at-least-once. A transient failure is retried with backoff and then
dead-lettered, and a retry is republished *before* the original message is
acknowledged so a crash cannot lose the event.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from bookings_service.events import bus
from bookings_service.events.contracts import EventValidationError, validate_event
from bookings_service.models import Booking, ProcessedEvent

logger = logging.getLogger(__name__)

QUEUE_NAME = "bookings.apartment-events"
BINDING_KEYS = ("apartment.deleted",)
MAX_RETRIES = 3
PROCESSED_RETENTION = timedelta(days=30)


class ApartmentEventConsumer:
    """Remove leftover bookings when their apartment has been hard-deleted."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        rabbitmq_url: str,
        *,
        drop_events: bool = False,
        retry_backoff_seconds: float = 1.0,
    ) -> None:
        self._session_factory = session_factory
        self._url = rabbitmq_url
        self._drop_events = drop_events
        self._retry_backoff_seconds = retry_backoff_seconds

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

    def prune_processed(self, retention: timedelta = PROCESSED_RETENTION) -> int:
        """Forget deduplication ids older than the retention window."""
        cutoff = datetime.now(timezone.utc) - retention
        with self._session_factory() as db:
            result = db.execute(
                delete(ProcessedEvent).where(ProcessedEvent.processed_at < cutoff)
            )
            db.commit()
            return int(result.rowcount or 0)

    async def _handle_message(self, message: Any, exchange: Any) -> None:
        """Process one message, retrying or dead-lettering transient failures."""
        try:
            event = json.loads(message.body)
            validate_event(event)

            headers = dict(message.headers or {})
            context = propagate.extract(headers)
            with trace.get_tracer(__name__).start_as_current_span(
                f"consumer.{event['event_type']}",
                context=context,
                kind=SpanKind.CONSUMER,
            ) as span:
                span.set_attribute("messaging.message_id", str(message.message_id))
                if self._drop_events:
                    logger.warning("EVENTS_DROP enabled: discarding %s", event["event_id"])
                else:
                    deleted = await asyncio.to_thread(self.apply, event)
                    span.set_attribute("booking.deleted", deleted)
                    logger.info("apartment.deleted removed %s booking(s)", deleted)
            await message.ack()
        except (EventValidationError, KeyError, ValueError) as exc:
            logger.error("rejecting invalid apartment event: %s", exc)
            await message.reject(requeue=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - DB/broker failures
            retry_count = int((message.headers or {}).get("x-retry-count", 0))
            if retry_count >= MAX_RETRIES:
                logger.error(
                    "apartment event failed after %d retries, dead-lettering: %s",
                    MAX_RETRIES,
                    exc,
                )
                await message.reject(requeue=False)
                return

            retry_count += 1
            wait_time = self._retry_backoff_seconds * (2**retry_count)
            logger.warning(
                "apartment event failed (attempt %d/%d), retrying in %ds: %s",
                retry_count,
                MAX_RETRIES,
                wait_time,
                exc,
            )
            # The message stays unacknowledged until the retry copy is safely
            # published. A crash before the ack redelivers the original.
            if wait_time:
                await asyncio.sleep(wait_time)
            await bus.publish_retry(exchange, message, retry_count)
            await message.ack()

    async def run(self, stop: asyncio.Event) -> None:
        """Consume until shutdown; each iteration survives broker restarts."""
        last_prune = time.monotonic()
        while not stop.is_set():
            connection = None
            channel = None
            try:
                connection = await bus.connect(self._url)
                channel = await connection.channel(publisher_confirms=True)
                await channel.set_qos(prefetch_count=50)
                exchange, queue = await bus.declare_consumer_topology(
                    channel, QUEUE_NAME, BINDING_KEYS
                )

                while not stop.is_set():
                    message = await queue.get(fail=False, timeout=1.0)
                    if message is not None:
                        await self._handle_message(message, exchange)

                    if time.monotonic() - last_prune >= 3600:
                        await asyncio.to_thread(self.prune_processed)
                        last_prune = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - broker availability
                logger.warning("apartment consumer disconnected, retrying: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                if channel is not None and not channel.is_closed:
                    try:
                        await channel.close()
                    except Exception:  # pragma: no cover - already broken
                        pass
                if connection is not None and not connection.is_closed:
                    try:
                        await connection.close()
                    except Exception:  # pragma: no cover - already broken
                        pass
