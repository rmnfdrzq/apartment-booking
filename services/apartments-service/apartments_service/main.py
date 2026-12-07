"""apartments-service entrypoint: apartment catalog (US1) and availability search (US3)."""

from apartments_service.app_factory import BackgroundTask, TAG_APARTMENTS, create_app
from apartments_service.config import get_settings
from apartments_service.database import SessionLocal
from apartments_service.events.consumer import BookingEventConsumer
from apartments_service.events.outbox import OutboxRelay
from apartments_service.routers import apartments, internal

settings = get_settings()

background_tasks: list[BackgroundTask] = []
if settings.events_enabled:
    outbox = OutboxRelay(SessionLocal, settings.rabbitmq_url)
    consumer = BookingEventConsumer(SessionLocal, settings.rabbitmq_url, drop_events=settings.events_drop)
    background_tasks.extend([outbox.run, consumer.run])

app = create_app(
    service="apartments-service",
    routers=[apartments.router, internal.router],
    tags=[TAG_APARTMENTS],
    title="Apartment Booking API - Apartments Service",
    background_tasks=background_tasks,
)
