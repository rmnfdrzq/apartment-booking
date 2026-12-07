"""bookings-service entrypoint: booking lifecycle (US2) and overlap prevention (US4)."""

from bookings_service.app_factory import BackgroundTask, TAG_BOOKINGS, create_app
from bookings_service.config import get_settings
from bookings_service.database import SessionLocal
from bookings_service.events.consumer import ApartmentEventConsumer
from bookings_service.events.outbox import OutboxRelay
from bookings_service.routers import bookings, internal

settings = get_settings()

background_tasks: list[BackgroundTask] = []
if settings.events_enabled:
    outbox = OutboxRelay(SessionLocal, settings.rabbitmq_url)
    consumer = ApartmentEventConsumer(SessionLocal, settings.rabbitmq_url, drop_events=settings.events_drop)
    background_tasks.extend([outbox.run, consumer.run])

app = create_app(
    service="bookings-service",
    routers=[bookings.router, internal.router],
    tags=[TAG_BOOKINGS],
    title="Apartment Booking API - Bookings Service",
    background_tasks=background_tasks,
)
