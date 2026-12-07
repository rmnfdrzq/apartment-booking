"""Baseline schema for apartments-service.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "apartments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("address", sa.String(length=255), nullable=False),
        sa.Column("price_per_night", sa.Float(), nullable=False),
        sa.Column("max_guests", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Enum("ACTIVE", "DELETING", name="apartmentstatus"),
            server_default="ACTIVE",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_apartments_status", "apartments", ["status"])
    op.create_index("ix_apartments_created_at_id", "apartments", ["created_at", "id"])

    op.create_table(
        "booking_occupancy",
        sa.Column("booking_id", sa.String(length=36), nullable=False),
        sa.Column("apartment_id", sa.String(length=36), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("status", sa.Enum("CONFIRMED", "CANCELLED", name="bookingstatus"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("booking_id"),
    )
    op.create_index("ix_booking_occupancy_apartment_id", "booking_occupancy", ["apartment_id"])
    op.create_index(
        "ix_occupancy_apartment_status_dates",
        "booking_occupancy",
        ["apartment_id", "status", "start_date", "end_date"],
    )

    op.create_table(
        "processed_events",
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("event_id"),
    )

    op.create_table(
        "apartment_outbox_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("aggregate_id", sa.String(length=36), nullable=False),
        sa.Column("aggregate_version", sa.Integer(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_apartment_outbox_events_event_type", "apartment_outbox_events", ["event_type"])
    op.create_index("ix_apartment_outbox_events_aggregate_id", "apartment_outbox_events", ["aggregate_id"])


def downgrade() -> None:
    op.drop_index("ix_apartment_outbox_events_aggregate_id", table_name="apartment_outbox_events")
    op.drop_index("ix_apartment_outbox_events_event_type", table_name="apartment_outbox_events")
    op.drop_table("apartment_outbox_events")
    op.drop_table("processed_events")
    op.drop_index("ix_occupancy_apartment_status_dates", table_name="booking_occupancy")
    op.drop_index("ix_booking_occupancy_apartment_id", table_name="booking_occupancy")
    op.drop_table("booking_occupancy")
    op.drop_index("ix_apartments_created_at_id", table_name="apartments")
    op.drop_index("ix_apartments_status", table_name="apartments")
    op.drop_table("apartments")
