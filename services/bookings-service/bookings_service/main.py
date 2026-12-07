"""bookings-service entrypoint: booking lifecycle (US2) and overlap prevention (US4)."""

from bookings_service.app_factory import TAG_BOOKINGS, create_app
from bookings_service.routers import bookings

app = create_app(
    service="bookings-service",
    routers=[bookings.router],
    tags=[TAG_BOOKINGS],
    title="Apartment Booking API - Bookings Service",
)
