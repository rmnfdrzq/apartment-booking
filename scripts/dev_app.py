"""Local development composition of both services (never used in Docker Compose).

Serves ``/apartments`` and ``/bookings`` on one port so the demo script and the
UI can run without nginx. Each router still uses its own service's database
dependency and configuration; this module only wires them into one process.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services" / "apartments-service"))
sys.path.insert(0, str(ROOT / "services" / "bookings-service"))

from apartments_service.app_factory import TAG_APARTMENTS, create_app  # noqa: E402
from apartments_service.routers import apartments  # noqa: E402
from bookings_service.app_factory import TAG_BOOKINGS  # noqa: E402
from bookings_service.routers import bookings  # noqa: E402

app = create_app(
    service="dev-monolith",
    routers=[apartments.router, bookings.router],
    tags=[TAG_APARTMENTS, TAG_BOOKINGS],
    title="Apartment Booking API (local development)",
)
