"""Shared pytest fixtures for the test suite."""

import os
from collections.abc import Generator
from pathlib import Path

# Force in-memory SQLite for all test executions BEFORE app imports
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings

# Clear settings cache so it loads the test in-memory DATABASE_URL
get_settings.cache_clear()

from app.database import Base, get_db
from app.main import app

# Isolated in-memory SQLite engine with StaticPool
TEST_DATABASE_URL = "sqlite:///:memory:"

test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

TestingSessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=test_engine,
)


@pytest.fixture(scope="function")
def db_session() -> Generator[Session, None, None]:
    """Provide a clean in-memory database session with fresh schema per test function."""
    Base.metadata.create_all(bind=test_engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)


@pytest.fixture(scope="function")
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """Provide a TestClient with get_db overridden to yield fresh test sessions."""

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


# Frontend files live in frontend/public; the backend Docker image does not contain them
# (the frontend has its own container), so UI tests are skipped there.
FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "public" / "index.html"
requires_frontend = pytest.mark.skipif(
    not FRONTEND_INDEX.is_file(),
    reason="frontend files are served by the frontend container, not by the backend image",
)
