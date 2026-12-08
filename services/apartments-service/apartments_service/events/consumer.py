"""booking.* projection consumer for apartments-service.

The consumer is idempotent twice over: ``processed_events`` rejects a repeated
``event_id``, and ``aggregate_version`` rejects a stale update that arrives
after a newer one.

Delivery is at-least-once. A transient failure is retried with backoff and then
dead-lettered, and a retry is republished *before* the original message is
acknowledged so a crash cannot lose the event.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from apartments_service.events import bus
from apartments_service.events.contracts import EventValidationError, validate_event
from apartments_service.models import BookingOccupancy, BookingStatus, ProcessedEvent

logger = logging.getLogger(__name__)

QUEUE_NAME = "apartments.booking-events"
BINDING_KEYS = ("booking.created", "booking.updated", "booking.cancelled")
MAX_RETRIES = 3
PROCESSED_RETENTION = timedelta(days=30)


class BookingEventConsumer:
    """Maintain booking_occupancy from booking.* events, exactly once by event id."""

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
                    await asyncio.to_thread(self.apply, event)
            await message.ack()
        except (EventValidationError, KeyError, ValueError) as exc:
            logger.error("rejecting invalid booking event: %s", exc)
            await message.reject(requeue=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - DB/broker failures
            retry_count = int((message.headers or {}).get("x-retry-count", 0))
            if retry_count >= MAX_RETRIES:
                logger.error(
                    "booking event failed after %d retries, dead-lettering: %s",
                    MAX_RETRIES,
                    exc,
                )
                await message.reject(requeue=False)
                return

            retry_count += 1
            wait_time = self._retry_backoff_seconds * (2**retry_count)
            logger.warning(
                "booking event failed (attempt %d/%d), retrying in %ds: %s",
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
                logger.warning("booking consumer disconnected, retrying: %s", exc)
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
