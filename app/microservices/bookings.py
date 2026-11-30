"""bookings-service: booking lifecycle (US2) and overlap prevention (US4).

Run with: uvicorn app.microservices.bookings:app
Behind the gateway it receives every request under /bookings.
"""

from app.app_factory import TAG_BOOKINGS, create_app
from app.routers import bookings

app = create_app(
    service="bookings-service",
    routers=[bookings.router],
    tags=[TAG_BOOKINGS],
    title="Apartment Booking API - Bookings Service",
)
