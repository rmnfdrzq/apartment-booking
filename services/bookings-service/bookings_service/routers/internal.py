"""Private service-to-service API for bookings-service."""

from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from bookings_service.database import get_db
from bookings_service.internal_auth import require_internal_token
from bookings_service.models import Booking, BookingStatus
from bookings_service.schemas import ActiveBookingsResponse, OccupancyItem, PurgedBookings

router = APIRouter(
    prefix="/internal",
    tags=["Internal"],
    include_in_schema=False,
    dependencies=[Depends(require_internal_token)],
)


@router.get(
    "/apartments/{apartment_id}/active-bookings",
    response_model=ActiveBookingsResponse,
    summary="Count active stays for an apartment",
    description="Used by the delete guard: fail closed if this service is unavailable.",
)
def active_bookings(
    apartment_id: str,
    as_of: Optional[date] = Query(None, description="Defaults to today"),
    db: Session = Depends(get_db),
) -> ActiveBookingsResponse:
    current_day = as_of or date.today()
    active = db.scalar(
        select(func.count())
        .select_from(Booking)
        .where(
            Booking.apartment_id == apartment_id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.end_date > current_day,
        )
    )
    return ActiveBookingsResponse(
        apartment_id=apartment_id,
        as_of=current_day,
        active=int(active or 0),
    )


@router.delete(
    "/apartments/{apartment_id}/bookings",
    response_model=PurgedBookings,
    summary="Purge historical bookings for an apartment",
    description="Deletes cancelled and finished bookings; idempotent.",
)
def purge_bookings(
    apartment_id: str,
    as_of: Optional[date] = Query(None, description="Defaults to today"),
    db: Session = Depends(get_db),
) -> PurgedBookings:
    current_day = as_of or date.today()
    result = db.execute(
        delete(Booking).where(
            Booking.apartment_id == apartment_id,
            (Booking.status == BookingStatus.CANCELLED) | (Booking.end_date <= current_day),
        )
    )
    db.commit()
    return PurgedBookings(deleted=int(result.rowcount or 0))


@router.get(
    "/bookings/occupancy",
    response_model=List[OccupancyItem],
    summary="Booking occupancy feed",
    description="Paginated feed used by apartments-service to build/rebuild its read model.",
)
def occupancy_feed(
    updated_since: Optional[datetime] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> List[OccupancyItem]:
    statement = select(Booking)
    if updated_since is not None:
        statement = statement.where(Booking.updated_at > updated_since)
    statement = statement.order_by(Booking.updated_at.asc(), Booking.id.asc()).offset(offset).limit(limit)
    return [
        OccupancyItem(
            booking_id=booking.id,
            apartment_id=booking.apartment_id,
            start_date=booking.start_date,
            end_date=booking.end_date,
            status=booking.status,
            version=booking.version,
        )
        for booking in db.scalars(statement).all()
    ]
