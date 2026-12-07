#!/usr/bin/env python3
"""Rebuild apartments-service ``booking_occupancy`` from the bookings feed.

The incremental path is the ``booking.*`` event consumer. This script is the
reconciliation path: it drops the local projection and replays the authoritative
paginated feed from ``GET /internal/bookings/occupancy``.

    python scripts/rebuild_projection.py

Both services must be running (or reachable) and ``INTERNAL_API_TOKEN`` must
match. The script prints how many rows it restored.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services" / "apartments-service"))

from sqlalchemy import delete  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from apartments_service.clients import BookingsClient  # noqa: E402
from apartments_service.config import get_settings  # noqa: E402
from apartments_service.database import SessionLocal  # noqa: E402
from apartments_service.models import BookingOccupancy, BookingStatus  # noqa: E402

PAGE_SIZE = 500


class OccupancyFeed(Protocol):
    def occupancy_feed(
        self, updated_since: Optional[str] = None, limit: int = 500, offset: int = 0
    ) -> list[dict[str, Any]]: ...


def _row_from_feed(item: dict[str, Any]) -> BookingOccupancy:
    return BookingOccupancy(
        booking_id=str(item["booking_id"]),
        apartment_id=str(item["apartment_id"]),
        start_date=date.fromisoformat(str(item["start_date"])),
        end_date=date.fromisoformat(str(item["end_date"])),
        status=BookingStatus(str(item["status"])),
        version=int(item["version"]),
    )


def rebuild_projection(
    session_factory: sessionmaker[Session],
    feed: OccupancyFeed,
    *,
    page_size: int = PAGE_SIZE,
    progress: Optional[Callable[[int], None]] = None,
) -> int:
    """Replace the projection with a full replay of the feed; return row count."""
    with session_factory() as db:
        db.execute(delete(BookingOccupancy))
        db.commit()

    restored = 0
    offset = 0
    while True:
        page: list[dict[str, Any]] = list(
            feed.occupancy_feed(limit=page_size, offset=offset)
        )
        with session_factory() as db:
            for item in page:
                db.merge(_row_from_feed(item))
            db.commit()
        restored += len(page)
        if progress is not None:
            progress(restored)
        if len(page) < page_size:
            return restored
        offset += page_size


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--feed-url", default=settings.bookings_service_url)
    parser.add_argument("--token", default=settings.internal_api_token)
    parser.add_argument("--page-size", type=int, default=PAGE_SIZE)
    args = parser.parse_args(argv)

    if not args.token:
        print("INTERNAL_API_TOKEN (or --token) is required", file=sys.stderr)
        return 2

    client = BookingsClient(args.feed_url, args.token, timeout=settings.internal_timeout_seconds)
    try:
        restored = rebuild_projection(
            SessionLocal,
            client,
            page_size=args.page_size,
            progress=lambda total: print(f"restored {total} booking(s)", file=sys.stderr),
        )
    finally:
        client.close()
    print(f"projection rebuilt from {args.feed_url}: {restored} booking(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
