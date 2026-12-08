"""Index the unpublished-outbox query.

Revision ID: 0002_outbox_index
Revises: 0001_initial
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0002_outbox_index"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_apartment_outbox_unpublished",
        "apartment_outbox_events",
        ["published_at", "created_at"],
    )
    op.create_index(
        "ix_processed_events_processed_at",
        "processed_events",
        ["processed_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_processed_events_processed_at", table_name="processed_events")
    op.drop_index("ix_apartment_outbox_unpublished", table_name="apartment_outbox_events")
