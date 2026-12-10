"""track synthetic versus live source event provenance

Revision ID: e5214f7a2c19
Revises: d94e7a6c1f02
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e5214f7a2c19"
down_revision: Union[str, None] = "d94e7a6c1f02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.add_column(
        "source_events",
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column("source_events", "is_synthetic", server_default=None)


def downgrade() -> None:
    op.drop_column("source_events", "is_synthetic")
