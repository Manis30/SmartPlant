"""persist action prerequisites for coordinated work

Revision ID: d4e70c319a62
Revises: c3a91e7d6b20
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d4e70c319a62"
down_revision: Union[str, None] = "c3a91e7d6b20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "work_actions",
        sa.Column(
            "depends_on_action_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.alter_column("work_actions", "depends_on_action_ids", server_default=None)


def downgrade() -> None:
    op.drop_column("work_actions", "depends_on_action_ids")
