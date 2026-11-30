"""apartments-service: apartment catalog (US1) and availability search (US3).

Run with: uvicorn app.microservices.apartments:app
Behind the gateway it receives every request under /apartments.
"""

from app.app_factory import TAG_APARTMENTS, create_app
from app.routers import apartments

app = create_app(
    service="apartments-service",
    routers=[apartments.router],
    tags=[TAG_APARTMENTS],
    title="Apartment Booking API - Apartments Service",
)
