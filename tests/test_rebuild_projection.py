"""The projection rebuild must reproduce the same search result as the event path."""

from datetime import date
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from apartments_service.database import Base
from apartments_service.models import Apartment, BookingOccupancy, BookingStatus
from apartments_service.services.apartment_service import search_available_apartments
from scripts.rebuild_projection import rebuild_projection


class FakeFeed:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[int, int]] = []

    def occupancy_feed(
        self, updated_since: str | None = None, limit: int = 500, offset: int = 0
    ) -> list[dict[str, Any]]:
        self.calls.append((limit, offset))
        return self.rows[offset : offset + limit]


def make_session_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


def feed_row(booking_id: str, apartment_id: str, status: str = "CONFIRMED") -> dict[str, Any]:
    return {
        "booking_id": booking_id,
        "apartment_id": apartment_id,
        "start_date": "2026-11-10",
        "end_date": "2026-11-15",
        "status": status,
        "version": 1,
    }


def add_apartment(db: Session, title: str) -> Apartment:
    apartment = Apartment(title=title, address="Gedimino pr. 1", price_per_night=80.0, max_guests=2)
    db.add(apartment)
    db.commit()
    db.refresh(apartment)
    return apartment


def test_rebuild_replaces_the_projection_and_paginates() -> None:
    factory = make_session_factory()
    with factory() as db:
        db.add(
            BookingOccupancy(
                booking_id="stale",
                apartment_id="old",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 2),
                status=BookingStatus.CONFIRMED,
                version=1,
            )
        )
        db.commit()

    feed = FakeFeed([feed_row("b-1", "apt-1"), feed_row("b-2", "apt-2", "CANCELLED")])
    restored = rebuild_projection(factory, feed, page_size=1)

    assert restored == 2
    assert feed.calls == [(1, 0), (1, 1), (1, 2)]
    with factory() as db:
        assert db.get(BookingOccupancy, "stale") is None
        assert db.get(BookingOccupancy, "b-1").apartment_id == "apt-1"
        assert db.get(BookingOccupancy, "b-2").status == BookingStatus.CANCELLED


def test_rebuild_matches_incremental_search_results() -> None:
    factory = make_session_factory()
    with factory() as db:
        free = add_apartment(db, "Free")
        busy = add_apartment(db, "Busy")
        free_id, busy_id = free.id, busy.id

    rebuild_projection(factory, FakeFeed([feed_row("b-1", busy_id)]))

    with factory() as db:
        found = [a.id for a in search_available_apartments(db, date(2026, 11, 12), date(2026, 11, 14))]

    assert found == [free_id]
