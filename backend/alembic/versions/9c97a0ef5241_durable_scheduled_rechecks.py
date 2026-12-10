"""persist due-time recovery rechecks for the follow-through worker

Revision ID: 9c97a0ef5241
Revises: f50b4e916d88
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "9c97a0ef5241"
down_revision: Union[str, None] = "f50b4e916d88"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "scheduled_jobs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("plant_id", sa.String(length=32), nullable=False),
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("work_action_id", sa.String(length=36), nullable=True),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("dedupe_key", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("run_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("locked_until_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_category", sa.String(length=64), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["case_id"], ["incident_cases.id"]),
        sa.ForeignKeyConstraint(["plant_id"], ["plants.id"]),
        sa.ForeignKeyConstraint(["work_action_id"], ["work_actions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plant_id", "dedupe_key", name="uq_scheduled_job_plant_dedupe"),
    )
    op.create_index("ix_scheduled_jobs_plant_id", "scheduled_jobs", ["plant_id"])
    op.create_index("ix_scheduled_jobs_case_id", "scheduled_jobs", ["case_id"])
    op.create_index("ix_scheduled_jobs_work_action_id", "scheduled_jobs", ["work_action_id"])
    op.create_index("ix_scheduled_jobs_status", "scheduled_jobs", ["status"])
    op.create_index("ix_scheduled_jobs_run_at_utc", "scheduled_jobs", ["run_at_utc"])
    op.create_index("ix_scheduled_jobs_due", "scheduled_jobs", ["status", "run_at_utc", "locked_until_utc"])


def downgrade() -> None:
    op.drop_index("ix_scheduled_jobs_due", table_name="scheduled_jobs")
    op.drop_index("ix_scheduled_jobs_run_at_utc", table_name="scheduled_jobs")
    op.drop_index("ix_scheduled_jobs_status", table_name="scheduled_jobs")
    op.drop_index("ix_scheduled_jobs_work_action_id", table_name="scheduled_jobs")
    op.drop_index("ix_scheduled_jobs_case_id", table_name="scheduled_jobs")
    op.drop_index("ix_scheduled_jobs_plant_id", table_name="scheduled_jobs")
    op.drop_table("scheduled_jobs")
