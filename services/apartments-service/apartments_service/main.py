"""apartments-service entrypoint: apartment catalog (US1) and availability search (US3)."""

from apartments_service.app_factory import TAG_APARTMENTS, create_app
from apartments_service.routers import apartments, internal

app = create_app(
    service="apartments-service",
    routers=[apartments.router, internal.router],
    tags=[TAG_APARTMENTS],
    title="Apartment Booking API - Apartments Service",
)
