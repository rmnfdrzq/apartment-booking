"""Business logic and overlap validation engine for bookings.

Apartment existence and price are obtained from the authoritative
apartments-service quote endpoint; this service never reads the apartments
table.
"""

import time
import logging
import time
from opentelemetry import trace
from typing import Any, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from bookings_service.clients import ApartmentNotFound, ApartmentsClient, UpstreamUnavailable
from bookings_service.events.contracts import build_event
from bookings_service.events.outbox import enqueue
from bookings_service.models import Booking, BookingStatus
from bookings_service.schemas import BookingCreate, BookingUpdate


def active_overlap_condition(start_date: date, end_date: date) -> ColumnElement[bool]:
    """SQL condition matching confirmed bookings that overlap [start_date, end_date)."""
    return and_(
        Booking.status == BookingStatus.CONFIRMED,
        Booking.start_date < end_date,
        Booking.end_date > start_date,
    )


def check_date_overlap(
    db: Session,
    apartment_id: str,
    start_date: date,
    end_date: date,
    exclude_booking_id: Optional[str] = None,
) -> bool:
    """Return True when the requested window overlaps an active booking."""
    query = db.query(Booking).filter(
        Booking.apartment_id == apartment_id,
        active_overlap_condition(start_date, end_date),
    )
    if exclude_booking_id:
        query = query.filter(Booking.id != exclude_booking_id)
    return query.first() is not None


def _upstream_unavailable(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=detail,
        headers={"Retry-After": "5"},
    )


def _get_quote(client: ApartmentsClient, apartment_id: str) -> dict[str, Any]:
    """Fetch the authoritative quote, translating dependency failures."""
    try:
        return client.get_quote(apartment_id)
    except ApartmentNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Apartment with ID '{apartment_id}' not found.",
        ) from None
    except UpstreamUnavailable as exc:
        raise _upstream_unavailable(
            "The apartment catalog is temporarily unavailable; no booking was created."
        ) from exc


def _commit_booking(
    db: Session, client: ApartmentsClient, apartment_id: str
) -> None:
    """Commit booking changes; re-check the apartment if the FK/constraint fires."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        try:
            client.get_quote(apartment_id)
        except ApartmentNotFound:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Apartment with ID '{apartment_id}' not found.",
            ) from None
        except UpstreamUnavailable:
            pass
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Database constraint violation while persisting booking.",
        ) from exc


def _booking_event_data(booking: Booking) -> dict[str, Any]:
    """Serialise the booking fields the occupancy projection needs."""
    return {
        "booking_id": booking.id,
        "apartment_id": booking.apartment_id,
        "start_date": booking.start_date.isoformat(),
        "end_date": booking.end_date.isoformat(),
        "status": booking.status.value,
        "total_price": booking.total_price,
        "version": booking.version,
    }


def _enqueue_booking_event(db: Session, booking: Booking, event_type: str) -> None:
    """Add a booking lifecycle event to the outbox in the caller's transaction."""
    enqueue(
        db,
        build_event(
            event_type=event_type,
            aggregate_id=booking.id,
            aggregate_version=booking.version,
            data=_booking_event_data(booking),
        ),
    )


def create_booking(db: Session, data: BookingCreate, client: ApartmentsClient) -> Booking:
    """Create a booking after validating the apartment and availability."""
    if data.start_date >= data.end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Check-in date (start_date) must be strictly before check-out date (end_date).",
        )

    quote = _get_quote(client, data.apartment_id)

    try:
        # Start an immediate transaction to prevent race conditions during overlap check.
        # This is specific to SQLite and ensures no other connection can write during this block.
        db.execute(text("BEGIN IMMEDIATE"))

        if check_date_overlap(db, data.apartment_id, data.start_date, data.end_date):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Apartment is not available for the requested date range: "
                    f"{data.start_date} to {data.end_date}. Collides with an existing booking."
                ),
            )
    except HTTPException:
        db.rollback()
        raise

    nights = (data.end_date - data.start_date).days
    total_price = round(nights * float(quote["price_per_night"]), 2)

    booking = Booking(
        apartment_id=data.apartment_id,
        guest_name=data.guest_name,
        guest_email=data.guest_email,
        start_date=data.start_date,
        end_date=data.end_date,
        total_price=total_price,
        status=BookingStatus.CONFIRMED,
    )
    db.add(booking)
    db.flush()
    _enqueue_booking_event(db, booking, "booking.created")
    _commit_booking(db, client, data.apartment_id)
    db.refresh(booking)
    return booking


def get_booking_by_id(db: Session, booking_id: str) -> Optional[Booking]:
    """Retrieve a single booking by ID."""
    return db.query(Booking).filter(Booking.id == booking_id).first()


def get_all_bookings(
    db: Session,
    apartment_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[Booking]:
    """Retrieve bookings with pagination, optionally filtered by apartment."""
    query = db.query(Booking)
    if apartment_id and apartment_id.strip():
        query = query.filter(Booking.apartment_id == apartment_id.strip())
    return query.order_by(Booking.start_date.asc()).offset(offset).limit(limit).all()


def update_booking(
    db: Session, booking_id: str, data: BookingUpdate, client: ApartmentsClient
) -> Booking:
    """Update a booking, re-validating availability and recalculating the price."""
    booking = get_booking_by_id(db, booking_id)
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Booking with ID '{booking_id}' not found.",
        )

    if booking.status == BookingStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot modify a cancelled booking.",
        )

    target_apartment_id = data.apartment_id or booking.apartment_id
    target_start_date = data.start_date or booking.start_date
    target_end_date = data.end_date or booking.end_date

    if target_start_date >= target_end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Check-in date (start_date) must be strictly before check-out date (end_date).",
        )

    quote = _get_quote(client, target_apartment_id)

    dates_or_apartment_changed = (
        target_apartment_id != booking.apartment_id
        or target_start_date != booking.start_date
        or target_end_date != booking.end_date
    )

    if dates_or_apartment_changed:
        try:
            db.execute(text("BEGIN IMMEDIATE"))
            exclude_id = booking.id if target_apartment_id == booking.apartment_id else None
            if check_date_overlap(
                db,
                target_apartment_id,
                target_start_date,
                target_end_date,
                exclude_booking_id=exclude_id,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Apartment is not available for the updated date range: "
                        f"{target_start_date} to {target_end_date}. Collides with an existing booking."
                    ),
                )
        except HTTPException:
            db.rollback()
            raise

    if data.guest_name is not None:
        booking.guest_name = data.guest_name
    if data.guest_email is not None:
        booking.guest_email = data.guest_email

    if dates_or_apartment_changed:
        booking.apartment_id = target_apartment_id
        booking.start_date = target_start_date
        booking.end_date = target_end_date
        nights = (target_end_date - target_start_date).days
        booking.total_price = round(nights * float(quote["price_per_night"]), 2)

    booking.version += 1
    db.flush()
    _enqueue_booking_event(db, booking, "booking.updated")
    _commit_booking(db, client, target_apartment_id)
    db.refresh(booking)
    return booking


def cancel_booking(db: Session, booking_id: str) -> Booking:
    """Transition a booking to CANCELLED, freeing its dates."""
    booking = get_booking_by_id(db, booking_id)
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Booking with ID '{booking_id}' not found.",
        )

    if booking.status != BookingStatus.CANCELLED:
        booking.status = BookingStatus.CANCELLED
        booking.version += 1
        db.flush()
        _enqueue_booking_event(db, booking, "booking.cancelled")
        db.commit()
        db.refresh(booking)

    return booking
