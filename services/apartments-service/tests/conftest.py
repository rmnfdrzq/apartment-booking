"""Shared pytest fixtures for apartments-service."""

import os
import uuid
from collections.abc import Generator
from datetime import date
from typing import Any

# Force in-memory SQLite BEFORE the service imports its settings.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ.pop("RABBITMQ_URL", None)
os.environ.pop("EVENTS_ENABLED", None)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from apartments_service.config import get_settings

get_settings.cache_clear()

from apartments_service.clients import (  # noqa: E402
    UpstreamUnavailable,
    get_bookings_client,
)
from apartments_service.database import Base, get_db  # noqa: E402
from apartments_service.main import app  # noqa: E402
from apartments_service.models import BookingOccupancy, BookingStatus  # noqa: E402

TEST_DATABASE_URL = "sqlite:///:memory:"

test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


class FakeBookingsClient:
    """In-memory stand-in for the bookings-service occupancy and guards."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.unavailable = False
        self.purged: list[str] = []

    def add_booking(
        self,
        apartment_id: str,
        start: date,
        end: date,
        status: str = "CONFIRMED",
    ) -> str:
        booking_id = str(uuid.uuid4())
        self.rows.append(
            {
                "booking_id": booking_id,
                "apartment_id": apartment_id,
                "start_date": start,
                "end_date": end,
                "status": status,
                "version": 1,
            }
        )
        return booking_id

    def cancel(self, booking_id: str) -> None:
        for row in self.rows:
            if row["booking_id"] == booking_id:
                row["status"] = "CANCELLED"
                row["version"] += 1

    def move(self, booking_id: str, start: date, end: date) -> None:
        for row in self.rows:
            if row["booking_id"] == booking_id:
                row["start_date"] = start
                row["end_date"] = end
                row["version"] += 1

    def occupancy_feed(
        self,
        updated_since: str | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if self.unavailable:
            raise UpstreamUnavailable("fake bookings-service is down")
        return self.rows[offset : offset + limit]

    def active_bookings(self, apartment_id: str, as_of: str | None = None) -> int:
        if self.unavailable:
            raise UpstreamUnavailable("fake bookings-service is down")
        current_day = date.fromisoformat(as_of) if as_of else date.today()
        return sum(
            1
            for row in self.rows
            if row["apartment_id"] == apartment_id
            and row["status"] == "CONFIRMED"
            and row["end_date"] > current_day
        )

    def purge_bookings(self, apartment_id: str, as_of: str | None = None) -> int:
        if self.unavailable:
            raise UpstreamUnavailable("fake bookings-service is down")
        current_day = date.fromisoformat(as_of) if as_of else date.today()
        keep: list[dict[str, Any]] = []
        deleted = 0
        for row in self.rows:
            if row["apartment_id"] != apartment_id:
                keep.append(row)
            elif row["status"] == "CANCELLED" or row["end_date"] <= current_day:
                deleted += 1
            else:
                keep.append(row)
        self.rows = keep
        self.purged.append(apartment_id)
        return deleted


class OccupancyProjection:
    """Write rows straight into the local read model, bypassing the event bus."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def add_booking(
        self,
        apartment_id: str,
        start: date,
        end: date,
        status: str = "CONFIRMED",
        version: int = 1,
    ) -> str:
        booking_id = str(uuid.uuid4())
        self.db.add(
            BookingOccupancy(
                booking_id=booking_id,
                apartment_id=apartment_id,
                start_date=start,
                end_date=end,
                status=BookingStatus(status),
                version=version,
            )
        )
        self.db.commit()
        return booking_id

    def _get(self, booking_id: str) -> BookingOccupancy:
        row = self.db.get(BookingOccupancy, booking_id)
        assert row is not None
        return row

    def cancel(self, booking_id: str) -> None:
        row = self._get(booking_id)
        row.status = BookingStatus.CANCELLED
        row.version += 1
        self.db.commit()

    def move(self, booking_id: str, start: date, end: date) -> None:
        row = self._get(booking_id)
        row.start_date = start
        row.end_date = end
        row.version += 1
        self.db.commit()


@pytest.fixture
def session_factory(db_session: Session):
    """Factory bound to the same in-memory database the API fixtures use."""
    return TestingSessionLocal


@pytest.fixture(scope="function")
def db_session() -> Generator[Session, None, None]:
    """Provide a clean in-memory database with a fresh schema per test."""
    Base.metadata.create_all(bind=test_engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def bookings_client() -> FakeBookingsClient:
    return FakeBookingsClient()


@pytest.fixture
def occupancy(db_session: Session) -> OccupancyProjection:
    return OccupancyProjection(db_session)


@pytest.fixture(scope="function")
def client(
    db_session: Session, bookings_client: FakeBookingsClient
) -> Generator[TestClient, None, None]:
    """Provide a TestClient with the DB and bookings dependency overridden."""

    def override_get_db() -> Generator[Session, None, None]:
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_bookings_client] = lambda: bookings_client
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
