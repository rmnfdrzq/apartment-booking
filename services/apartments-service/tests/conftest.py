"""Shared pytest fixtures for apartments-service."""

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

from apartments_service.config import get_settings

get_settings.cache_clear()

from apartments_service.database import Base, get_db  # noqa: E402
from apartments_service.main import app  # noqa: E402

TEST_DATABASE_URL = "sqlite:///:memory:"

test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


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
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """Provide a TestClient whose database dependency points at the test session."""

    def override_get_db() -> Generator[Session, None, None]:
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
