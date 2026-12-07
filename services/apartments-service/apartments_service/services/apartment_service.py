"""Business logic for the apartment catalog (US1) and availability search (US3).

Bookings are never read from this service's database. Availability and the
delete guard are answered by bookings-service through its private HTTP API.
"""

from datetime import date
from typing import Iterable, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apartments_service.clients import BookingsClient, UpstreamUnavailable
from apartments_service.models import Apartment
from apartments_service.schemas import ApartmentCreate, ApartmentUpdate

FEED_PAGE_SIZE = 500


def _not_found(apartment_id: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Apartment with ID '{apartment_id}' not found.",
    )


def _active_bookings_conflict(apartment_id: str, count: Optional[int] = None) -> HTTPException:
    amount = f"{count} active booking(s)" if count else "active bookings"
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"Apartment with ID '{apartment_id}' has {amount}. "
            "Cancel or wait for these stays to finish before deleting the apartment."
        ),
    )


def _dependency_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The booking service is temporarily unavailable; please retry.",
        headers={"Retry-After": "5"},
    )


def _get_or_404(db: Session, apartment_id: str) -> Apartment:
    apartment = get_apartment_by_id(db, apartment_id)
    if apartment is None:
        raise _not_found(apartment_id)
    return apartment


def create_apartment(db: Session, data: ApartmentCreate) -> Apartment:
    """Persist a new apartment listing."""
    apartment = Apartment(**data.model_dump())
    db.add(apartment)
    db.commit()
    db.refresh(apartment)
    return apartment


CATALOG_ORDER = (Apartment.created_at.asc(), Apartment.id.asc())


def get_apartments(db: Session, limit: int = 100, offset: int = 0) -> List[Apartment]:
    """Return a page of apartments in stable creation order."""
    statement = select(Apartment).order_by(*CATALOG_ORDER).offset(offset).limit(limit)
    return list(db.scalars(statement).all())


def _overlapping_apartment_ids(
    client: BookingsClient, start_date: date, end_date: date
) -> set[str]:
    """Collect apartment IDs whose confirmed stays overlap [start_date, end_date)."""
    overlapping: set[str] = set()
    offset = 0
    while True:
        page: Iterable[dict] = client.occupancy_feed(limit=FEED_PAGE_SIZE, offset=offset)
        rows = list(page)
        for row in rows:
            if row["status"] != "CONFIRMED":
                continue
            row_start = date.fromisoformat(str(row["start_date"]))
            row_end = date.fromisoformat(str(row["end_date"]))
            if row_start < end_date and row_end > start_date:
                overlapping.add(row["apartment_id"])
        if len(rows) < FEED_PAGE_SIZE:
            break
        offset += FEED_PAGE_SIZE
    return overlapping


def search_available_apartments(
    db: Session,
    start_date: date,
    end_date: date,
    client: BookingsClient,
    limit: int = 100,
    offset: int = 0,
) -> List[Apartment]:
    """Return apartments with no confirmed booking overlapping [start_date, end_date).

    The overlap set comes from bookings-service, so availability search and
    booking creation share one authoritative rule.
    """
    if start_date >= end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Check-in date (start_date) must be strictly before check-out date (end_date).",
        )

    try:
        unavailable = _overlapping_apartment_ids(client, start_date, end_date)
    except UpstreamUnavailable as exc:
        raise _dependency_unavailable() from exc

    statement = select(Apartment)
    if unavailable:
        statement = statement.where(Apartment.id.notin_(unavailable))
    statement = statement.order_by(*CATALOG_ORDER).offset(offset).limit(limit)
    return list(db.scalars(statement).all())


def get_apartment_by_id(db: Session, apartment_id: str) -> Optional[Apartment]:
    """Return a single apartment, or None if it does not exist."""
    return db.get(Apartment, apartment_id)


def update_apartment(db: Session, apartment_id: str, data: ApartmentUpdate) -> Apartment:
    """Apply a partial update: only fields present in the request are changed.

    Existing bookings keep their stored total_price, so a price change never
    alters reservations that were already confirmed.
    """
    apartment = _get_or_404(db, apartment_id)

    changes = data.model_dump(exclude_unset=True)
    if not changes:
        return apartment

    for field, value in changes.items():
        setattr(apartment, field, value)

    db.commit()
    db.refresh(apartment)
    return apartment


def delete_apartment(
    db: Session,
    apartment_id: str,
    client: BookingsClient,
    today: Optional[date] = None,
) -> None:
    """Delete an apartment unless guests still have an active stay in it.

    The guard and the purge are owned by bookings-service. Purging first removes
    cancelled/finished bookings; if an active booking appears concurrently the
    delete either fails loudly (shared-FK stage) or is compensated by a
    ``apartment.deleted`` event that lets bookings-service clean up.
    """
    apartment = _get_or_404(db, apartment_id)
    current_day = (today or date.today()).isoformat()

    try:
        active = client.active_bookings(apartment_id, as_of=current_day)
    except UpstreamUnavailable as exc:
        raise _dependency_unavailable() from exc

    if active:
        raise _active_bookings_conflict(apartment_id, active)

    try:
        client.purge_bookings(apartment_id, as_of=current_day)
    except UpstreamUnavailable as exc:
        raise _dependency_unavailable() from exc

    db.delete(apartment)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _active_bookings_conflict(apartment_id) from None
