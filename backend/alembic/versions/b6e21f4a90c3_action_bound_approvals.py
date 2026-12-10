"""bind approvals to actions and plan snapshots

Revision ID: b6e21f4a90c3
Revises: 8c2f4e671b30
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b6e21f4a90c3"
down_revision: Union[str, None] = "8c2f4e671b30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("action_id", sa.String(length=36), nullable=True))
    op.add_column("approvals", sa.Column("plan_snapshot_hash", sa.String(length=64), nullable=True))
    op.create_foreign_key(
        "fk_approvals_action_id_work_actions", "approvals", "work_actions", ["action_id"], ["id"]
    )
    op.create_index("ix_approvals_action_id", "approvals", ["action_id"])
    op.create_index("ix_approvals_action_status", "approvals", ["action_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_approvals_action_status", table_name="approvals")
    op.drop_index("ix_approvals_action_id", table_name="approvals")
    op.drop_constraint("fk_approvals_action_id_work_actions", "approvals", type_="foreignkey")
    op.drop_column("approvals", "plan_snapshot_hash")
    op.drop_column("approvals", "action_id")
