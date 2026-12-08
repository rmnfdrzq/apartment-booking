"""Business logic and overlap validation engine for bookings.

Apartment existence and price are obtained from the authoritative
apartments-service quote endpoint; this service never reads the apartments
table.
"""

import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, List, Optional

from fastapi import HTTPException, status
from opentelemetry import trace
from sqlalchemy import ColumnElement, and_, delete, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from bookings_service.clients import ApartmentNotFound, ApartmentsClient, UpstreamUnavailable
from bookings_service.events.contracts import build_event
from bookings_service.events.outbox import enqueue
from bookings_service.models import Booking, BookingStatus, IdempotencyKey
from bookings_service.schemas import BookingCreate, BookingUpdate, BookingResponse

logger = logging.getLogger(__name__)

# A retried checkout is realistic within days, not weeks. Older keys are pruned
# on the next idempotent write so the table stays bounded.
IDEMPOTENCY_RETENTION = timedelta(days=7)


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


def _begin_immediate(db: Session) -> None:
    """Acquire SQLite's write lock so overlap-check + insert is serialized.

    Without ``BEGIN IMMEDIATE`` two concurrent requests can both read "free"
    before either inserts, producing a double booking.
    """
    try:
        db.execute(text("BEGIN IMMEDIATE"))
    except OperationalError as exc:
        db.rollback()
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The booking database is busy; please retry.",
                headers={"Retry-After": "1"},
            ) from exc
        raise


def _current_trace_id() -> str:
    span_context = trace.get_current_span().get_span_context()
    return format(span_context.trace_id, "032x") if span_context.is_valid else "0" * 32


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
    db: Session, client: Optional[ApartmentsClient], apartment_id: str
) -> None:
    """Commit booking changes; re-check the apartment if the FK/constraint fires."""
    try:
        db.commit()
    except OperationalError as exc:
        db.rollback()
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The booking database is busy; please retry.",
                headers={"Retry-After": "1"},
            ) from exc
        raise
    except IntegrityError as exc:
        db.rollback()
        if client is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Database constraint violation while persisting booking.",
            ) from exc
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


def _enqueue_booking_event(
    db: Session, booking: Booking, event_type: str
) -> dict[str, Any]:
    """Add a booking lifecycle event to the outbox in the caller's transaction."""
    event = build_event(
        event_type=event_type,
        aggregate_id=booking.id,
        aggregate_version=booking.version,
        data=_booking_event_data(booking),
    )
    enqueue(db, event)
    return event


def create_booking(
    db: Session,
    data: BookingCreate,
    client: ApartmentsClient,
    idempotency_key: Optional[str] = None,
) -> BookingResponse:
    """Create a booking after validating the apartment and availability.

    The idempotency lookup happens *after* the write lock is acquired. Two
    simultaneous retries with the same key therefore cannot both insert: the
    second one sees the stored response and replays it.
    """
    started_at = time.perf_counter()

    if data.start_date >= data.end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Check-in date (start_date) must be strictly before check-out date (end_date).",
        )

    quote_started_at = time.perf_counter()
    quote = _get_quote(client, data.apartment_id)
    quote_latency = time.perf_counter() - quote_started_at

    _begin_immediate(db)
    try:
        if idempotency_key:
            cached = db.get(IdempotencyKey, idempotency_key)
            if cached is not None:
                db.rollback()
                return BookingResponse.model_validate_json(cached.response_body)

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
    db.refresh(booking)
    event = _enqueue_booking_event(db, booking, "booking.created")

    if idempotency_key:
        cutoff = datetime.now(timezone.utc) - IDEMPOTENCY_RETENTION
        db.execute(delete(IdempotencyKey).where(IdempotencyKey.created_at < cutoff))
        response_json = BookingResponse.model_validate(booking).model_dump_json()
        db.add(
            IdempotencyKey(
                key=idempotency_key,
                response_body=response_json,
                status_code=status.HTTP_201_CREATED,
            )
        )

    _commit_booking(db, client, data.apartment_id)
    db.refresh(booking)

    response = BookingResponse.model_validate(booking)
    logger.info(
        "booking.created booking_id=%s apartment_id=%s trace_id=%s "
        "correlation_id=%s quote_latency_ms=%.1f total_latency_ms=%.1f",
        booking.id,
        data.apartment_id,
        _current_trace_id(),
        event.get("correlation_id"),
        quote_latency * 1000,
        (time.perf_counter() - started_at) * 1000,
    )
    return response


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

    original_version = booking.version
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

    _begin_immediate(db)
    try:
        # Serialize with other updates and detect a change committed while the
        # quote was in flight; otherwise a guest-info update could revert dates.
        db.refresh(booking)
        if booking.version != original_version:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Booking was modified concurrently; please retry the update.",
            )
        if booking.status == BookingStatus.CANCELLED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot modify a cancelled booking.",
            )

        if dates_or_apartment_changed:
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

    # Serialize with create/update: without the write lock a concurrent update
    # can reuse the same version number and the projection would drop one of
    # the two events as stale.
    _begin_immediate(db)
    try:
        db.refresh(booking)
        if booking.status == BookingStatus.CANCELLED:
            # Already cancelled: release the lock without bumping the version.
            db.rollback()
            return booking

        booking.status = BookingStatus.CANCELLED
        booking.version += 1
        db.flush()
        _enqueue_booking_event(db, booking, "booking.cancelled")
        _commit_booking(db, client=None, apartment_id=booking.apartment_id)
        db.refresh(booking)
    except HTTPException:
        db.rollback()
        raise

    return booking
