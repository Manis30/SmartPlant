"""Add explicit contribution margin basis to production orders."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9a4c71e2f60"
down_revision: Union[str, None] = "c184e9a2d730"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("production_orders", sa.Column("contribution_margin_per_hour", sa.Float(), nullable=True))
    op.add_column("production_orders", sa.Column("margin_basis_reference", sa.String(length=240), nullable=True))


def downgrade() -> None:
    op.drop_column("production_orders", "margin_basis_reference")
    op.drop_column("production_orders", "contribution_margin_per_hour")
