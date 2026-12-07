"""Private service-to-service API for apartments-service."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from apartments_service.database import get_db
from apartments_service.internal_auth import require_internal_token
from apartments_service.models import Apartment, ApartmentStatus
from apartments_service.schemas import ApartmentQuote

router = APIRouter(
    prefix="/internal",
    tags=["Internal"],
    include_in_schema=False,
    dependencies=[Depends(require_internal_token)],
)


@router.get(
    "/apartments/{apartment_id}/quote",
    response_model=ApartmentQuote,
    summary="Authoritative apartment quote",
    description="Return the current price and capacity, or 404 if the apartment is absent or being deleted.",
)
def get_quote(apartment_id: str, db: Session = Depends(get_db)) -> ApartmentQuote:
    apartment = db.get(Apartment, apartment_id)
    if apartment is None or apartment.status != ApartmentStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Apartment with ID '{apartment_id}' not found.",
        )
    return ApartmentQuote(
        apartment_id=apartment.id,
        price_per_night=apartment.price_per_night,
        max_guests=apartment.max_guests,
        status=apartment.status.value,
    )
