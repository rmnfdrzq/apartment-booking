"""Runtime configuration for apartments-service."""

import os
from functools import lru_cache
from pathlib import Path


class Settings:
    """Service settings; everything is environment-driven for Docker Compose."""

    def __init__(self) -> None:
        self.base_dir: Path = Path(__file__).resolve().parent.parent
        self.data_dir: Path = self.base_dir / "data"

        default_db_path = (self.data_dir / "apartments.db").as_posix()
        self.database_url: str = (
            os.getenv("APARTMENTS_DATABASE_URL")
            or os.getenv("DATABASE_URL")
            or f"sqlite:///{default_db_path}"
        )

        self.service_name = "apartments-service"
        self.app_title: str = "Apartment Booking API - Apartments Service"
        self.app_description: str = (
            "Apartment catalog, availability search, and the booking occupancy read model."
        )
        self.app_version: str = "1.0.0"

        # Service-to-service communication
        self.bookings_service_url: str = os.getenv(
            "BOOKINGS_SERVICE_URL", "http://bookings-service:8000"
        ).rstrip("/")
        self.internal_api_token: str = os.getenv("INTERNAL_API_TOKEN", "")
        self.internal_timeout_seconds: float = float(os.getenv("INTERNAL_TIMEOUT_SECONDS", "5.0"))

        # RabbitMQ / event projection
        self.rabbitmq_url: str = os.getenv("RABBITMQ_URL", "")
        self.events_enabled: bool = bool(self.rabbitmq_url) and os.getenv(
            "EVENTS_ENABLED", "true"
        ).strip().lower() not in {"0", "false", "no"}
        # Dev-only fault injection: acknowledge without applying to simulate a lost message.
        self.events_drop: bool = os.getenv("EVENTS_DROP", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }

    def ensure_data_dir(self) -> None:
        """Create the data directory when using a file-based SQLite database."""
        if self.database_url.startswith("sqlite") and ":memory:" not in self.database_url:
            self.data_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()
