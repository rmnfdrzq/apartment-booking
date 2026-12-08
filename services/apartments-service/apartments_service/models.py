"""SQLAlchemy models owned by apartments-service.

Availability is answered from ``booking_occupancy``, a local read model fed by
bookings-service events; no booking table is owned or queried here.
"""

import enum
import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Date, DateTime, Enum, Float, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from apartments_service.database import Base


class ApartmentStatus(str, enum.Enum):
    """Lifecycle state used by the delete protocol."""

    ACTIVE = "ACTIVE"
    DELETING = "DELETING"


class BookingStatus(str, enum.Enum):
    """Booking lifecycle status mirrored from bookings-service."""

    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"


class Apartment(Base):
    """Apartment property listing available for rental."""

    __tablename__ = "apartments"
    __table_args__ = (Index("ix_apartments_created_at_id", "created_at", "id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    address: Mapped[str] = mapped_column(String(255), nullable=False)
    price_per_night: Mapped[float] = mapped_column(Float, nullable=False)
    max_guests: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[ApartmentStatus] = mapped_column(
        Enum(ApartmentStatus),
        default=ApartmentStatus.ACTIVE,
        server_default=ApartmentStatus.ACTIVE.value,
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BookingOccupancy(Base):
    """Read model of bookings, used for availability search (US3)."""

    __tablename__ = "booking_occupancy"
    __table_args__ = (
        Index("ix_occupancy_apartment_status_dates", "apartment_id", "status", "start_date", "end_date"),
    )

    booking_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    apartment_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[BookingStatus] = mapped_column(Enum(BookingStatus), nullable=False)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ProcessedEvent(Base):
    """Consumer-side deduplication of at-least-once events."""

    __tablename__ = "processed_events"
    __table_args__ = (Index("ix_processed_events_processed_at", "processed_at"),)

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OutboxEvent(Base):
    """Transactional outbox for events published by this service."""

    __tablename__ = "apartment_outbox_events"
    __table_args__ = (
        Index("ix_apartment_outbox_unpublished", "published_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    aggregate_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    aggregate_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
