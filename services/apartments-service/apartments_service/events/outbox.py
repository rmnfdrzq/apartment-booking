"""Transactional-outbox relay for apartments-service.

Pending rows are claimed inside a short ``BEGIN IMMEDIATE`` transaction, then
published one by one. A crash between publish and ``published_at`` simply
re-publishes the event; consumers deduplicate by ``event_id``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from apartments_service.events import bus
from apartments_service.models import OutboxEvent

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
IDLE_SECONDS = 0.5


class OutboxRelay:
    """Publish uncommitted outbox rows to RabbitMQ at least once."""

    def __init__(self, session_factory: sessionmaker[Session], rabbitmq_url: str) -> None:
        self._session_factory = session_factory
        self._url = rabbitmq_url

    def fetch_pending(self) -> list[tuple[str, dict[str, Any]]]:
        """Read a batch of unpublished events under a short write lock."""
        with self._session_factory() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            try:
                rows = db.scalars(
                    select(OutboxEvent)
                    .where(OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.created_at.asc(), OutboxEvent.id.asc())
                    .limit(BATCH_SIZE)
                ).all()
                pending = [(row.id, json.loads(row.payload)) for row in rows]
            finally:
                db.rollback()
        return pending

    def mark_published(self, event_id: str) -> None:
        with self._session_factory() as db:
            row = db.get(OutboxEvent, event_id)
            if row is not None and row.published_at is None:
                row.published_at = datetime.now(timezone.utc)
                db.commit()

    async def run(self, stop: asyncio.Event) -> None:
        """Relay rows until stopped; broker failures leave rows unpublished."""
        connection = None
        while not stop.is_set():
            try:
                if connection is None or connection.is_closed:
                    connection = await bus.connect(self._url)
                channel = await connection.channel(publisher_confirms=True)
                exchange = await bus.declare_publisher(channel)

                while not stop.is_set():
                    pending = await asyncio.to_thread(self.fetch_pending)
                    for event_id, event in pending:
                        await bus.publish_event(exchange, event)
                        await asyncio.to_thread(self.mark_published, event_id)
                    if not pending:
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=IDLE_SECONDS)
                        except asyncio.TimeoutError:
                            pass
                await channel.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - depends on broker availability
                logger.warning("outbox relay error, retrying: %s", exc)
                await asyncio.sleep(1.0)
        if connection is not None and not connection.is_closed:
            await connection.close()


def enqueue(db: Session, event: dict[str, Any]) -> OutboxEvent:
    """Add an outbox row inside the caller's transaction."""
    row = OutboxEvent(
        id=str(event["event_id"]),
        event_type=str(event["event_type"]),
        aggregate_id=str(event["aggregate_id"]),
        aggregate_version=int(event["aggregate_version"]),
        payload=json.dumps(event, separators=(",", ":")),
    )
    db.add(row)
    return row
