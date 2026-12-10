"""track EHS incident data provenance

Revision ID: f012a6bc934e
Revises: e5214f7a2c19
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f012a6bc934e"
down_revision: Union[str, None] = "e5214f7a2c19"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.add_column(
        "ehs_incidents",
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column("ehs_incidents", "is_synthetic", server_default=None)


def downgrade() -> None:
    op.drop_column("ehs_incidents", "is_synthetic")
