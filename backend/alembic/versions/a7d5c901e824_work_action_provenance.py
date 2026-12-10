"""track work action data provenance

Revision ID: a7d5c901e824
Revises: f012a6bc934e
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a7d5c901e824"
down_revision: Union[str, None] = "f012a6bc934e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.add_column(
        "work_actions",
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column("work_actions", "is_synthetic", server_default=None)
    op.execute(
        "UPDATE work_actions AS wa SET is_synthetic = ic.is_synthetic "
        "FROM incident_cases AS ic WHERE ic.id = wa.case_id"
    )


def downgrade() -> None:
    op.drop_column("work_actions", "is_synthetic")
