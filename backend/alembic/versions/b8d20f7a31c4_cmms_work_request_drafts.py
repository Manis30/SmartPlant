"""persist approved SmartPlant to CMMS work request drafts

Revision ID: b8d20f7a31c4
Revises: 9c97a0ef5241
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "b8d20f7a31c4"
down_revision: Union[str, None] = "9c97a0ef5241"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "cmms_work_request_drafts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("plant_id", sa.String(length=32), nullable=False),
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("work_action_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("prepared_by_role", sa.String(length=64), nullable=False),
        sa.Column("prepared_by_name", sa.String(length=120), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["plant_id"], ["plants.id"]),
        sa.ForeignKeyConstraint(["case_id"], ["incident_cases.id"]),
        sa.ForeignKeyConstraint(["work_action_id"], ["work_actions.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_cmms_work_request_drafts_plant_id", "cmms_work_request_drafts", ["plant_id"])
    op.create_index("ix_cmms_work_request_drafts_case_id", "cmms_work_request_drafts", ["case_id"])
    op.create_index("ix_cmms_work_request_drafts_status", "cmms_work_request_drafts", ["status"])
    op.create_index(
        "uq_cmms_work_request_draft_action",
        "cmms_work_request_drafts",
        ["work_action_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_cmms_work_request_draft_action", table_name="cmms_work_request_drafts")
    op.drop_index("ix_cmms_work_request_drafts_status", table_name="cmms_work_request_drafts")
    op.drop_index("ix_cmms_work_request_drafts_case_id", table_name="cmms_work_request_drafts")
    op.drop_index("ix_cmms_work_request_drafts_plant_id", table_name="cmms_work_request_drafts")
    op.drop_table("cmms_work_request_drafts")
