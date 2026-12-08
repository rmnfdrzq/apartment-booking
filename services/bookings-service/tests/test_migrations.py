"""Verify the Alembic baseline matches the service's own database."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("alembic")

SERVICE_DIR = Path(__file__).resolve().parents[1]


def table_names(database: Path) -> set[str]:
    with sqlite3.connect(database) as connection:
        return {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }


def test_alembic_upgrade_creates_only_this_service_schema(tmp_path: Path) -> None:
    database = tmp_path / "bookings.db"
    env = {
        **os.environ,
        "BOOKINGS_DATABASE_URL": f"sqlite:///{database}",
    }
    env.pop("DATABASE_URL", None)

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=SERVICE_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    tables = table_names(database)
    assert {
        "bookings",
        "booking_outbox_events",
        "processed_events",
        "idempotency_keys",
        "alembic_version",
    } <= tables
    assert "apartments" not in tables
    assert "booking_occupancy" not in tables
