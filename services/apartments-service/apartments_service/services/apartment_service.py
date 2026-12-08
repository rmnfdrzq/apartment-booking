"""Business logic for the apartment catalog (US1) and availability search (US3).

Bookings are never read from this service's database. Search is answered from
the locally maintained ``booking_occupancy`` projection; the delete guard is
the only correctness-critical call that still goes to bookings-service.
"""

from datetime import date
from typing import List, Optional

from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apartments_service.clients import BookingsClient, UpstreamUnavailable
from apartments_service.events.contracts import build_event
from apartments_service.events.outbox import enqueue
from apartments_service.models import Apartment, ApartmentStatus, BookingOccupancy, BookingStatus
from apartments_service.schemas import ApartmentCreate, ApartmentUpdate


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


def _get_any(db: Session, apartment_id: str) -> Optional[Apartment]:
    """Internal lookup that also sees DELETING apartments."""
    return db.get(Apartment, apartment_id)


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
    """Return a page of visible apartments in stable creation order."""
    statement = (
        select(Apartment)
        .where(Apartment.status == ApartmentStatus.ACTIVE)
        .order_by(*CATALOG_ORDER)
        .offset(offset)
        .limit(limit)
    )
    return list(db.scalars(statement).all())


def _overlapping_apartment_ids(db: Session, start_date: date, end_date: date) -> set[str]:
    """Apartment IDs with a confirmed stay overlapping [start_date, end_date)."""
    statement = (
        select(BookingOccupancy.apartment_id)
        .where(
            BookingOccupancy.status == BookingStatus.CONFIRMED,
            BookingOccupancy.start_date < end_date,
            BookingOccupancy.end_date > start_date,
        )
        .distinct()
    )
    return set(db.scalars(statement).all())


def search_available_apartments(
    db: Session,
    start_date: date,
    end_date: date,
    limit: int = 100,
    offset: int = 0,
) -> List[Apartment]:
    """Return apartments with no confirmed booking overlapping [start_date, end_date).

    The overlap set comes from the local occupancy projection, which is fed by
    booking.* events; search never waits for bookings-service.
    """
    if start_date >= end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Check-in date (start_date) must be strictly before check-out date (end_date).",
        )

    unavailable = _overlapping_apartment_ids(db, start_date, end_date)

    statement = select(Apartment).where(Apartment.status == ApartmentStatus.ACTIVE)
    if unavailable:
        statement = statement.where(Apartment.id.notin_(unavailable))
    statement = statement.order_by(*CATALOG_ORDER).offset(offset).limit(limit)
    return list(db.scalars(statement).all())


def get_apartment_by_id(db: Session, apartment_id: str) -> Optional[Apartment]:
    """Return a visible apartment; DELETING rows are hidden from public reads."""
    apartment = db.get(Apartment, apartment_id)
    if apartment is None or apartment.status != ApartmentStatus.ACTIVE:
        return None
    return apartment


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
    """Delete an apartment through the soft-delete state machine.

    1. Commit ``DELETING`` so the quote endpoint refuses new bookings.
    2. Ask bookings-service for the active-stay count. Restore ``ACTIVE`` and
       return 409 if any stay is still active.
    3. Purge historical bookings, hard-delete the row, and emit
       ``apartment.deleted`` in the same transaction.
    4. Any dependency failure leaves the apartment in ``DELETING`` and returns
       503, so the same request can be retried without exposing partial state.
    """
    apartment = _get_any(db, apartment_id)
    if apartment is None:
        raise _not_found(apartment_id)

    if apartment.status != ApartmentStatus.DELETING:
        apartment.status = ApartmentStatus.DELETING
        db.commit()
        db.refresh(apartment)

    current_day = (today or date.today()).isoformat()

    try:
        active = client.active_bookings(apartment_id, as_of=current_day)
    except UpstreamUnavailable as exc:
        raise _dependency_unavailable() from exc

    if active:
        apartment.status = ApartmentStatus.ACTIVE
        db.commit()
        db.refresh(apartment)
        raise _active_bookings_conflict(apartment_id, active)

    try:
        client.purge_bookings(apartment_id, as_of=current_day)
    except UpstreamUnavailable as exc:
        # Stay DELETING: retrying the request resumes from this point.
        raise _dependency_unavailable() from exc

    # The projection belongs to this service, so clean it up in the same
    # transaction as the hard delete instead of waiting for an event.
    db.execute(delete(BookingOccupancy).where(BookingOccupancy.apartment_id == apartment_id))
    enqueue(
        db,
        build_event(
            event_type="apartment.deleted",
            aggregate_id=apartment_id,
            aggregate_version=1,
            data={"apartment_id": apartment_id, "status": "DELETED"},
        ),
    )
    db.delete(apartment)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        leftover = db.get(Apartment, apartment_id)
        if leftover is not None:
            leftover.status = ApartmentStatus.ACTIVE
            db.commit()
        raise _active_bookings_conflict(apartment_id) from None
