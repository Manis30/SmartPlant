"""track one-time alerts for terminal ingest failures

Revision ID: f50b4e916d88
Revises: e216f8bc4831
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f50b4e916d88"
down_revision: Union[str, None] = "e216f8bc4831"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("event_ingest_jobs", sa.Column("dead_letter_alerted_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_ingest_jobs_dead_letter_alert_due",
        "event_ingest_jobs",
        ["plant_id", "status", "dead_letter_alerted_at_utc", "received_at_utc"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ingest_jobs_dead_letter_alert_due", table_name="event_ingest_jobs")
    op.drop_column("event_ingest_jobs", "dead_letter_alerted_at_utc")
