"""durable action commitments

Revision ID: 9a7b31c4d210
Revises: 0fa9a9800b53
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "9a7b31c4d210"
down_revision: Union[str, None] = "0fa9a9800b53"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "action_commitments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("work_action_id", sa.String(length=36), nullable=False),
        sa.Column("owner_role", sa.String(length=64), nullable=False),
        sa.Column("owner_name", sa.String(length=120), nullable=False),
        sa.Column("requested_due_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("due_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("last_chased_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("chase_count", sa.Integer(), nullable=False),
        sa.Column("completion_evidence", sa.Text(), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["case_id"], ["incident_cases.id"]),
        sa.ForeignKeyConstraint(["work_action_id"], ["work_actions.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_action_commitments_case_id", "action_commitments", ["case_id"])
    op.create_index("ix_action_commitments_status", "action_commitments", ["status"])
    op.create_index("ix_action_commitments_due", "action_commitments", ["status", "due_utc"])
    op.create_index("uq_action_commitments_action", "action_commitments", ["work_action_id"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_action_commitments_action", table_name="action_commitments")
    op.drop_index("ix_action_commitments_due", table_name="action_commitments")
    op.drop_index("ix_action_commitments_status", table_name="action_commitments")
    op.drop_index("ix_action_commitments_case_id", table_name="action_commitments")
    op.drop_table("action_commitments")
