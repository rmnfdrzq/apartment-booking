"""Local development composition of both services (never used in Docker Compose).

Serves ``/apartments`` and ``/bookings`` on one port so the demo script and the
UI can run without nginx. Each router still uses its own service's database
dependency and configuration; this module only wires them into one process.

Without a RabbitMQ URL, a tiny in-process relay moves committed outbox rows
between the two SQLite databases, so ``docker compose`` remains the only place
where the real broker is required.
"""

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services" / "apartments-service"))
sys.path.insert(0, str(ROOT / "services" / "bookings-service"))

from apartments_service.app_factory import BackgroundTask, TAG_APARTMENTS, create_app  # noqa: E402
from apartments_service.config import get_settings as get_apartments_settings  # noqa: E402
from apartments_service.database import Base as ApartmentsBase  # noqa: E402
from apartments_service.database import SessionLocal as ApartmentsSession  # noqa: E402
from apartments_service.database import engine as apartments_engine  # noqa: E402
from apartments_service.events.consumer import BookingEventConsumer  # noqa: E402
from apartments_service.events.outbox import OutboxRelay as ApartmentsOutbox  # noqa: E402
from apartments_service.models import OutboxEvent as ApartmentOutboxEvent  # noqa: E402
from apartments_service.routers import apartments  # noqa: E402
from apartments_service.routers import internal as apartments_internal  # noqa: E402
from bookings_service.app_factory import TAG_BOOKINGS  # noqa: E402
from bookings_service.config import get_settings as get_bookings_settings  # noqa: E402
from bookings_service.database import Base as BookingsBase  # noqa: E402
from bookings_service.database import SessionLocal as BookingsSession  # noqa: E402
from bookings_service.database import engine as bookings_engine  # noqa: E402
from bookings_service.events.consumer import ApartmentEventConsumer  # noqa: E402
from bookings_service.events.outbox import OutboxRelay as BookingsOutbox  # noqa: E402
from bookings_service.models import OutboxEvent as BookingOutboxEvent  # noqa: E402
from bookings_service.routers import bookings  # noqa: E402
from bookings_service.routers import internal as bookings_internal  # noqa: E402

from sqlalchemy import select  # noqa: E402

# One process serves both schemas in local development, so both databases must
# exist before the first request. Compose runs `alembic upgrade head` instead.
get_apartments_settings().ensure_data_dir()
ApartmentsBase.metadata.create_all(bind=apartments_engine)
get_bookings_settings().ensure_data_dir()
BookingsBase.metadata.create_all(bind=bookings_engine)

POLL_SECONDS = 0.05


async def relay_outbox_locally(stop: asyncio.Event) -> None:
    """Deliver committed outbox rows in-process when no broker is configured."""
    booking_consumer = BookingEventConsumer(ApartmentsSession, "")
    apartment_consumer = ApartmentEventConsumer(BookingsSession, "")

    def pending(session_factory, model) -> list[tuple[str, dict]]:
        with session_factory() as db:
            rows = db.scalars(
                select(model)
                .where(model.published_at.is_(None))
                .order_by(model.created_at.asc(), model.id.asc())
                .limit(100)
            ).all()
            return [(row.id, json.loads(row.payload)) for row in rows]

    def mark_published(session_factory, model, event_id: str) -> None:
        with session_factory() as db:
            row = db.get(model, event_id)
            if row is not None:
                row.published_at = datetime.now(timezone.utc)
                db.commit()

    while not stop.is_set():
        for event_id, event in pending(ApartmentsSession, ApartmentOutboxEvent):
            if event["event_type"] == "apartment.deleted":
                apartment_consumer.apply(event)
            mark_published(ApartmentsSession, ApartmentOutboxEvent, event_id)

        for event_id, event in pending(BookingsSession, BookingOutboxEvent):
            if event["event_type"].startswith("booking."):
                booking_consumer.apply(event)
            mark_published(BookingsSession, BookingOutboxEvent, event_id)

        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except asyncio.TimeoutError:
            pass


settings = get_apartments_settings()
background_tasks: list[BackgroundTask] = []
if settings.events_enabled:
    # The real broker is configured: reuse the production workers.
    background_tasks.extend(
        [
            ApartmentsOutbox(ApartmentsSession, settings.rabbitmq_url).run,
            BookingEventConsumer(
                ApartmentsSession, settings.rabbitmq_url, drop_events=settings.events_drop
            ).run,
            BookingsOutbox(BookingsSession, settings.rabbitmq_url).run,
            ApartmentEventConsumer(
                BookingsSession, settings.rabbitmq_url, drop_events=settings.events_drop
            ).run,
        ]
    )
else:
    background_tasks.append(relay_outbox_locally)

app = create_app(
    service="dev-monolith",
    routers=[
        apartments.router,
        bookings.router,
        apartments_internal.router,
        bookings_internal.router,
    ],
    tags=[TAG_APARTMENTS, TAG_BOOKINGS],
    title="Apartment Booking API (local development)",
    background_tasks=background_tasks,
)
