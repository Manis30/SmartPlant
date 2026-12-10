"""track source freshness and origin for MES production line context

Revision ID: da514ce2806b
Revises: c61ab40289df
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "da514ce2806b"
down_revision: Union[str, None] = "c61ab40289df"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.add_column("production_lines", sa.Column("source_updated_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("production_lines", sa.Column("is_synthetic", sa.Boolean(), server_default=sa.true(), nullable=False))
    op.alter_column("production_lines", "is_synthetic", server_default=None)


def downgrade() -> None:
    op.drop_column("production_lines", "is_synthetic")
    op.drop_column("production_lines", "source_updated_at_utc")
