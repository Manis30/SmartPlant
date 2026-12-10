"""index source sequence streams for replay protection

Revision ID: d94e7a6c1f02
Revises: c82f4a9e17d6
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op

revision: str = "d94e7a6c1f02"
down_revision: Union[str, None] = "c82f4a9e17d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_source_events_stream_sequence",
        "source_events",
        ["plant_id", "source_domain", "source_id", "source_sequence"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_source_events_stream_sequence", table_name="source_events")
