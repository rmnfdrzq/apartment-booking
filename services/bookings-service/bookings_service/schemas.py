"""Pydantic schemas for data validation and API serialization."""

from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bookings_service.models import BookingStatus

# Common email regex pattern to validate format without external dependencies
EMAIL_REGEX = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


# -----------------------------------------------------------------------------
# Booking Schemas
# -----------------------------------------------------------------------------


class BookingBase(BaseModel):
    """Base fields for bookings."""

    model_config = ConfigDict(str_strip_whitespace=True)

    guest_name: str = Field(..., min_length=1, max_length=255, description="Full name of the guest")
    guest_email: str = Field(
        ...,
        pattern=EMAIL_REGEX,
        description="Valid contact email of the guest",
    )
    start_date: date = Field(..., description="Check-in date (inclusive)")
    end_date: date = Field(..., description="Check-out date (exclusive)")


class BookingCreate(BookingBase):
    """Payload for creating a new booking."""

    apartment_id: str = Field(..., min_length=1, description="ID of the apartment being booked")

    model_config = ConfigDict(
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "apartment_id": "c9bf9e57-1685-4c89-bafb-ff5af830be8a",
                "guest_name": "Elena Rossi",
                "guest_email": "elena.rossi@example.com",
                "start_date": "2026-12-01",
                "end_date": "2026-12-05",
            }
        },
    )

    @model_validator(mode="after")
    def validate_date_order(self) -> "BookingCreate":
        """Ensure check-in date is strictly before check-out date."""
        if self.start_date >= self.end_date:
            raise ValueError("start_date must be strictly before end_date")
        return self


class BookingUpdate(BaseModel):
    """Payload for updating an existing booking."""

    model_config = ConfigDict(
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "end_date": "2026-12-06",
                "guest_email": "elena.updated@example.com",
            }
        },
    )

    apartment_id: Optional[str] = Field(None, min_length=1, description="Move booking to a different apartment ID")
    guest_name: Optional[str] = Field(None, min_length=1, max_length=255)
    guest_email: Optional[str] = Field(None, pattern=EMAIL_REGEX)
    start_date: Optional[date] = None
    end_date: Optional[date] = None

    @model_validator(mode="after")
    def validate_date_order(self) -> "BookingUpdate":
        """Ensure check-in is before check-out if both dates are provided."""
        if self.start_date is not None and self.end_date is not None:
            if self.start_date >= self.end_date:
                raise ValueError("start_date must be strictly before end_date")
        return self


class BookingResponse(BaseModel):
    """Serialized booking response."""

    id: str
    apartment_id: str
    guest_name: str
    guest_email: str
    start_date: date
    end_date: date
    total_price: float
    status: BookingStatus
    created_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "id": "7fa85f64-5717-4562-b3fc-2c963f66afa6",
                "apartment_id": "c9bf9e57-1685-4c89-bafb-ff5af830be8a",
                "guest_name": "Elena Rossi",
                "guest_email": "elena.rossi@example.com",
                "start_date": "2026-12-01",
                "end_date": "2026-12-05",
                "total_price": 440.0,
                "status": "CONFIRMED",
                "created_at": "2026-11-09T10:15:00Z",
            }
        },
    )


# -----------------------------------------------------------------------------
# Error Schemas (for OpenAPI Documentation)
# -----------------------------------------------------------------------------


class ErrorResponse(BaseModel):
    """Standard error response payload."""

    detail: str = Field(..., description="Human-readable error explanation")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "detail": "Apartment is not available for the requested date range: 2026-12-01 to 2026-12-05. Collides with an existing booking."
            }
        }
    )


class ValidationErrorItem(BaseModel):
    """Validation error item detail."""

    loc: list[str | int] = Field(..., description="Path to the invalid field")
    msg: str = Field(..., description="Validation failure explanation")
    type: str = Field(..., description="Error classification identifier")


class ValidationErrorResponse(BaseModel):
    """FastAPI request validation error response payload (HTTP 422)."""

    detail: list[ValidationErrorItem] = Field(..., description="List of field-level validation errors")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "detail": [
                    {
                        "loc": ["body", "price_per_night"],
                        "msg": "Input should be greater than 0",
                        "type": "greater_than",
                    }
                ]
            }
        }
    )


# -----------------------------------------------------------------------------
# Internal API schemas (service-to-service only)
# -----------------------------------------------------------------------------


class ActiveBookingsResponse(BaseModel):
    """Active confirmed stays for an apartment, used by the delete guard."""

    apartment_id: str
    as_of: date
    active: int


class PurgedBookings(BaseModel):
    """Result of an idempotent booking purge request."""

    deleted: int


class OccupancyItem(BaseModel):
    """One booking as exposed to the apartments occupancy projection."""

    booking_id: str
    apartment_id: str
    start_date: date
    end_date: date
    status: BookingStatus
    version: int
