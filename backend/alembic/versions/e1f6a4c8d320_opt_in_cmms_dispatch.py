"""add opt-in explicit CMMS draft dispatch and receipts

Revision ID: e1f6a4c8d320
Revises: d4e70c319a62
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e1f6a4c8d320"
down_revision: Union[str, None] = "d4e70c319a62"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "plant_cmms_routes",
        sa.Column("plant_id", sa.String(length=32), nullable=False),
        sa.Column("endpoint_url", sa.String(length=512), nullable=False),
        sa.Column("bearer_token_env_var", sa.String(length=96), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_by_role", sa.String(length=64), nullable=False),
        sa.Column("updated_by_name", sa.String(length=120), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["plant_id"], ["plants.id"]),
        sa.PrimaryKeyConstraint("plant_id"),
    )
    op.create_index("ix_plant_cmms_routes_enabled", "plant_cmms_routes", ["enabled"])
    op.add_column("cmms_work_request_drafts", sa.Column("submitted_by_role", sa.String(length=64), nullable=True))
    op.add_column("cmms_work_request_drafts", sa.Column("submitted_by_name", sa.String(length=120), nullable=True))
    op.add_column("cmms_work_request_drafts", sa.Column("submission_requested_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("cmms_work_request_drafts", sa.Column("attempted_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("cmms_work_request_drafts", sa.Column("accepted_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("cmms_work_request_drafts", sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("cmms_work_request_drafts", sa.Column("response_code", sa.Integer(), nullable=True))
    op.add_column("cmms_work_request_drafts", sa.Column("error_category", sa.String(length=64), nullable=True))
    op.alter_column("cmms_work_request_drafts", "attempt_count", server_default=None)


def downgrade() -> None:
    op.drop_column("cmms_work_request_drafts", "error_category")
    op.drop_column("cmms_work_request_drafts", "response_code")
    op.drop_column("cmms_work_request_drafts", "attempt_count")
    op.drop_column("cmms_work_request_drafts", "accepted_at_utc")
    op.drop_column("cmms_work_request_drafts", "attempted_at_utc")
    op.drop_column("cmms_work_request_drafts", "submission_requested_at_utc")
    op.drop_column("cmms_work_request_drafts", "submitted_by_name")
    op.drop_column("cmms_work_request_drafts", "submitted_by_role")
    op.drop_index("ix_plant_cmms_routes_enabled", table_name="plant_cmms_routes")
    op.drop_table("plant_cmms_routes")
