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
from apartments_service.config import get_settings as get_apartments_settings  # noqa: E402
from apartments_service.database import Base as ApartmentsBase  # noqa: E402
from apartments_service.database import engine as apartments_engine  # noqa: E402
from apartments_service.routers import apartments  # noqa: E402
from apartments_service.routers import internal as apartments_internal  # noqa: E402
from bookings_service.app_factory import TAG_BOOKINGS  # noqa: E402
from bookings_service.config import get_settings as get_bookings_settings  # noqa: E402
from bookings_service.database import Base as BookingsBase  # noqa: E402
from bookings_service.database import engine as bookings_engine  # noqa: E402
from bookings_service.routers import bookings  # noqa: E402
from bookings_service.routers import internal as bookings_internal  # noqa: E402

# One process serves both schemas in local development, so both databases must
# exist before the first request. Compose runs `alembic upgrade head` instead.
get_apartments_settings().ensure_data_dir()
ApartmentsBase.metadata.create_all(bind=apartments_engine)
get_bookings_settings().ensure_data_dir()
BookingsBase.metadata.create_all(bind=bookings_engine)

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
)
