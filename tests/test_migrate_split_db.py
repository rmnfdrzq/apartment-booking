"""Tests for scripts/migrate_split_db.py (legacy shared DB -> two service DBs)."""

import hashlib
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from apartments_service import models as apartments_models  # noqa: F401  (registers tables)
from apartments_service.database import Base as ApartmentsBase
from bookings_service import models as bookings_models  # noqa: F401  (registers tables)
from bookings_service.database import Base as BookingsBase
from scripts.migrate_split_db import MigrationError, migrate

LEGACY_SCHEMA = """
CREATE TABLE apartments (
    id VARCHAR(36) PRIMARY KEY,
    title VARCHAR(255) NOT NULL,
    description TEXT,
    address VARCHAR(255) NOT NULL,
    price_per_night FLOAT NOT NULL,
    max_guests INTEGER NOT NULL,
    status VARCHAR(8) NOT NULL,
    created_at DATETIME NOT NULL
);
CREATE TABLE bookings (
    id VARCHAR(36) PRIMARY KEY,
    apartment_id VARCHAR(36) NOT NULL REFERENCES apartments(id) ON DELETE RESTRICT,
    guest_name VARCHAR(255) NOT NULL,
    guest_email VARCHAR(255) NOT NULL,
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    total_price FLOAT NOT NULL,
    status VARCHAR(9) NOT NULL,
    created_at DATETIME NOT NULL
);
"""


def build_source(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(LEGACY_SCHEMA)
    connection.executemany(
        "INSERT INTO apartments VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("apt-1", "Old Town", "Cozy", "Pilies 1", 80.0, 2, "ACTIVE", "2026-01-01 10:00:00"),
            ("apt-2", "Alpine", None, "Monte 10", 120.0, 4, "ACTIVE", "2026-01-02 10:00:00"),
        ],
    )
    connection.executemany(
        "INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "book-1",
                "apt-1",
                "Elena",
                "elena@example.com",
                "2026-12-01",
                "2026-12-05",
                320.0,
                "CONFIRMED",
                "2026-02-01 10:00:00",
            ),
            (
                "book-2",
                "apt-2",
                "Marco",
                "marco@example.com",
                "2026-11-01",
                "2026-11-03",
                240.0,
                "CANCELLED",
                "2026-02-02 10:00:00",
            ),
        ],
    )
    connection.commit()
    connection.close()


def build_targets(apartments_db: Path, bookings_db: Path) -> None:
    apartments_engine = create_engine(f"sqlite:///{apartments_db}")
    ApartmentsBase.metadata.create_all(bind=apartments_engine)
    apartments_engine.dispose()
    bookings_engine = create_engine(f"sqlite:///{bookings_db}")
    BookingsBase.metadata.create_all(bind=bookings_engine)
    bookings_engine.dispose()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_migration_copies_each_table_and_never_touches_the_source(tmp_path: Path) -> None:
    source = tmp_path / "legacy.db"
    apartments_db = tmp_path / "apartments.db"
    bookings_db = tmp_path / "bookings.db"
    build_source(source)
    build_targets(apartments_db, bookings_db)
    before = sha256(source)

    migrate(source, apartments_db, bookings_db, force=False)

    assert sha256(source) == before

    apartments = sqlite3.connect(apartments_db)
    assert apartments.execute("SELECT COUNT(*) FROM apartments").fetchone()[0] == 2
    assert apartments.execute("SELECT title FROM apartments WHERE id = 'apt-1'").fetchone()[0] == "Old Town"
    assert not apartments.execute("SELECT name FROM sqlite_master WHERE name = 'bookings'").fetchall()
    apartments.close()

    bookings = sqlite3.connect(bookings_db)
    assert bookings.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 2
    assert bookings.execute("SELECT version FROM bookings WHERE id = 'book-1'").fetchone()[0] == 1
    assert not bookings.execute("SELECT name FROM sqlite_master WHERE name = 'apartments'").fetchall()
    bookings.close()


def test_migration_is_idempotent_only_with_force(tmp_path: Path) -> None:
    source = tmp_path / "legacy.db"
    apartments_db = tmp_path / "apartments.db"
    bookings_db = tmp_path / "bookings.db"
    build_source(source)
    build_targets(apartments_db, bookings_db)

    migrate(source, apartments_db, bookings_db, force=False)

    with pytest.raises(MigrationError, match="already contains"):
        migrate(source, apartments_db, bookings_db, force=False)

    migrate(source, apartments_db, bookings_db, force=True)


def test_migration_refuses_to_overwrite_the_source(tmp_path: Path) -> None:
    source = tmp_path / "legacy.db"
    bookings_db = tmp_path / "bookings.db"
    build_source(source)
    build_targets(source, bookings_db)

    with pytest.raises(MigrationError, match="must not be a migration target"):
        migrate(source, source, bookings_db, force=False)


def test_migration_requires_alembic_target_schema(tmp_path: Path) -> None:
    source = tmp_path / "legacy.db"
    apartments_db = tmp_path / "apartments.db"
    bookings_db = tmp_path / "bookings.db"
    build_source(source)
    build_targets(apartments_db, bookings_db)
    with sqlite3.connect(bookings_db) as connection:
        connection.execute("DROP TABLE bookings")

    with pytest.raises(MigrationError, match="target"):
        migrate(source, apartments_db, bookings_db, force=False)
