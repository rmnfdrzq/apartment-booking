#!/usr/bin/env python3
"""Copy the legacy shared SQLite database into the two service databases.

The legacy file contained both ``apartments`` and ``bookings``. After the split
each service owns one table set in its own file, with no foreign key between
them. This script is read-only on the source and verifies every copied table by
row count and a checksum of its business fields.

Run Alembic in both services first so the target schemas exist:

    (cd services/apartments-service && alembic upgrade head)
    (cd services/bookings-service && alembic upgrade head)

    python scripts/migrate_split_db.py \
        --source data/apartments.db \
        --apartments-db services/apartments-service/data/apartments.db \
        --bookings-db services/bookings-service/data/bookings.db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parent.parent

BUSINESS_FIELDS: dict[str, tuple[str, ...]] = {
    "apartments": (
        "id",
        "title",
        "description",
        "address",
        "price_per_night",
        "max_guests",
        "status",
        "created_at",
    ),
    "bookings": (
        "id",
        "apartment_id",
        "guest_name",
        "guest_email",
        "start_date",
        "end_date",
        "total_price",
        "status",
        "created_at",
    ),
}


class MigrationError(RuntimeError):
    """Raised when the source or a target database cannot be migrated safely."""


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Open the source without any possibility of writing to it.

    ``immutable=1`` also prevents SQLite from creating ``-wal``/``-shm``
    sidecars, so the legacy file is byte-for-byte untouched.
    """
    if not path.is_file():
        raise MigrationError(f"source database not found: {path}")
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)


def table_columns(connection: sqlite3.Connection, schema: str, table: str) -> list[str]:
    rows = connection.execute(f"PRAGMA {schema}.table_info('{table}')").fetchall()
    return [row[1] for row in rows]


def has_table(connection: sqlite3.Connection, schema: str, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if row is not None:
        return True
    return bool(connection.execute(f"PRAGMA {schema}.table_info('{table}')").fetchall())


def checksum(connection: sqlite3.Connection, schema: str, table: str, fields: Iterable[str]) -> str:
    columns = ", ".join(fields)
    rows = connection.execute(
        f"SELECT {columns} FROM {schema}.{table} ORDER BY id"
    ).fetchall()
    normalised = [tuple("" if value is None else str(value) for value in row) for row in rows]
    payload = json.dumps(normalised, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def copy_table(
    source: sqlite3.Connection, target: sqlite3.Connection, table: str, ignore_duplicates: bool = False
) -> int:
    if not has_table(source, "main", table):
        return 0

    source_columns = table_columns(source, "main", table)
    target_columns = set(table_columns(target, "main", table))
    if not target_columns:
        raise MigrationError(
            f"target is missing table {table!r}; run `alembic upgrade head` in that service first"
        )

    business = [field for field in BUSINESS_FIELDS[table] if field in source_columns]
    missing = [field for field in business if field not in target_columns]
    if missing:
        raise MigrationError(f"target table {table!r} is missing columns: {', '.join(missing)}")

    copy_columns = [column for column in source_columns if column in target_columns]
    if "id" not in copy_columns:
        raise MigrationError(f"table {table!r} has no id column")

    rows = source.execute(
        f"SELECT {', '.join(copy_columns)} FROM {table} ORDER BY id"
    ).fetchall()
    placeholders = ", ".join("?" for _ in copy_columns)
    verb = "INSERT OR IGNORE" if ignore_duplicates else "INSERT"
    target.executemany(
        f"{verb} INTO {table} ({', '.join(copy_columns)}) VALUES ({placeholders})",
        rows,
    )
    target.commit()
    return len(rows)


def migrate(source_path: Path, apartments_path: Path, bookings_path: Path, force: bool) -> None:
    if source_path.resolve() in {apartments_path.resolve(), bookings_path.resolve()}:
        raise MigrationError("the source database must not be a migration target")

    targets = {"apartments": apartments_path, "bookings": bookings_path}
    for table, path in targets.items():
        if not path.is_file():
            raise MigrationError(
                f"target database not found: {path} (run `alembic upgrade head` first)"
            )
        if path.stat().st_size > 0 and not force:
            try:
                existing = sqlite3.connect(path)
                count = existing.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.DatabaseError as exc:
                raise MigrationError(f"cannot read existing target {path}: {exc}") from exc
            finally:
                existing.close()
            if count:
                raise MigrationError(
                    f"target {path} already contains {count} {table} row(s); "
                    "pass --force to append anyway"
                )

    source = connect_readonly(source_path)
    targets_conn: dict[str, sqlite3.Connection] = {}
    try:
        for table, path in targets.items():
            targets_conn[table] = sqlite3.connect(path)
            targets_conn[table].execute("PRAGMA foreign_keys = OFF")

        for table in ("apartments", "bookings"):
            copied = copy_table(source, targets_conn[table], table, ignore_duplicates=force)
            source_count = (
                source.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if has_table(source, "main", table)
                else 0
            )
            target_count = targets_conn[table].execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if copied != source_count:
                raise MigrationError(f"{table}: copied {copied} of {source_count} row(s)")
            if target_count != source_count:
                raise MigrationError(
                    f"{table}: target holds {target_count} row(s), expected {source_count}"
                )
            fields = [
                field
                for field in BUSINESS_FIELDS[table]
                if field in table_columns(source, "main", table)
            ]
            if fields and checksum(source, "main", table, fields) != checksum(
                targets_conn[table], "main", table, fields
            ):
                raise MigrationError(f"{table}: checksum mismatch after copy")
            print(f"{table}: copied and verified {copied} row(s) -> {targets[table]}")
    finally:
        source.close()
        for connection in targets_conn.values():
            connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=ROOT / "data" / "apartments.db")
    parser.add_argument(
        "--apartments-db",
        type=Path,
        default=ROOT / "services" / "apartments-service" / "data" / "apartments.db",
    )
    parser.add_argument(
        "--bookings-db",
        type=Path,
        default=ROOT / "services" / "bookings-service" / "data" / "bookings.db",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="append into non-empty targets instead of refusing",
    )
    args = parser.parse_args(argv)

    try:
        migrate(args.source, args.apartments_db, args.bookings_db, args.force)
    except MigrationError as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    print("migration complete; the source database was not modified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
