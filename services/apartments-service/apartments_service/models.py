"""SQLAlchemy models owned by apartments-service.

``Booking`` is retained only until Stage 3/4 removes the shared-database reads.
"""

import enum
import uuid
from datetime import date, datetime
from typing import List, Optional

from sqlalchemy import (
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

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

    # Temporary shared-database relationship; removed with the physical split.
    bookings: Mapped[List["Booking"]] = relationship(
        "Booking", back_populates="apartment", passive_deletes="all"
    )


class Booking(Base):
    """Temporary mirror of the bookings table while both services share one file."""

    __tablename__ = "bookings"
    __table_args__ = (
        Index("ix_bookings_apartment_status_dates", "apartment_id", "status", "start_date", "end_date"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    apartment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("apartments.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    guest_name: Mapped[str] = mapped_column(String(255), nullable=False)
    guest_email: Mapped[str] = mapped_column(String(255), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    end_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    total_price: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[BookingStatus] = mapped_column(
        Enum(BookingStatus), default=BookingStatus.CONFIRMED, nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    apartment: Mapped["Apartment"] = relationship("Apartment", back_populates="bookings")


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
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ProcessedEvent(Base):
    """Consumer-side deduplication of at-least-once events."""

    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OutboxEvent(Base):
    """Transactional outbox for events published by this service."""

    __tablename__ = "apartment_outbox_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    aggregate_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    aggregate_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
