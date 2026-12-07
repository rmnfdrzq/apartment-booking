"""Shared pytest fixtures for bookings-service."""

import os
from collections.abc import Generator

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

from bookings_service.config import get_settings

get_settings.cache_clear()

from bookings_service.clients import (  # noqa: E402
    ApartmentNotFound,
    UpstreamUnavailable,
    get_apartments_client,
)
from bookings_service.database import Base, get_db  # noqa: E402
from bookings_service.main import app  # noqa: E402


class FakeApartmentsClient:
    """In-memory stand-in for the authoritative apartments-service quote."""

    def __init__(self) -> None:
        self.quotes: dict[str, dict[str, object]] = {}
        self.unavailable = False

    def add(self, apartment_id: str, price: float = 100.0, max_guests: int = 2) -> str:
        self.quotes[apartment_id] = {
            "apartment_id": apartment_id,
            "price_per_night": price,
            "max_guests": max_guests,
            "status": "ACTIVE",
        }
        return apartment_id

    def remove(self, apartment_id: str) -> None:
        self.quotes.pop(apartment_id, None)

    def get_quote(self, apartment_id: str) -> dict[str, object]:
        if self.unavailable:
            raise UpstreamUnavailable("fake apartments-service is down")
        if apartment_id not in self.quotes:
            raise ApartmentNotFound(apartment_id)
        return dict(self.quotes[apartment_id])


@pytest.fixture
def apartments_client() -> FakeApartmentsClient:
    return FakeApartmentsClient()

TEST_DATABASE_URL = "sqlite:///:memory:"

test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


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


@pytest.fixture(scope="function")
def client(
    db_session: Session, apartments_client: FakeApartmentsClient
) -> Generator[TestClient, None, None]:
    """Provide a TestClient with the DB and the apartments dependency overridden."""

    def override_get_db() -> Generator[Session, None, None]:
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_apartments_client] = lambda: apartments_client
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
