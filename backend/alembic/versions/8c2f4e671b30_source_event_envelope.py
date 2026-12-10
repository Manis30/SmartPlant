"""add source identity and receipt metadata

Revision ID: 8c2f4e671b30
Revises: 9a7b31c4d210
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "8c2f4e671b30"
down_revision: Union[str, None] = "9a7b31c4d210"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("source_events", sa.Column("source_id", sa.String(length=120), nullable=True))
    op.add_column("source_events", sa.Column("source_sequence", sa.BigInteger(), nullable=True))
    op.add_column("source_events", sa.Column("schema_version", sa.Integer(), nullable=True))
    op.add_column("source_events", sa.Column("payload_hash", sa.String(length=64), nullable=True))
    op.add_column("source_events", sa.Column("received_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE source_events SET source_id = source_domain WHERE source_id IS NULL")
    op.execute("UPDATE source_events SET schema_version = 1 WHERE schema_version IS NULL")
    op.execute("UPDATE source_events SET payload_hash = '' WHERE payload_hash IS NULL")
    op.execute("UPDATE source_events SET received_at_utc = occurred_at_utc WHERE received_at_utc IS NULL")
    op.alter_column("source_events", "source_id", nullable=False)
    op.alter_column("source_events", "schema_version", nullable=False)
    op.alter_column("source_events", "payload_hash", nullable=False)
    op.alter_column("source_events", "received_at_utc", nullable=False)
    op.create_index("ix_source_events_received_at_utc", "source_events", ["received_at_utc"])


def downgrade() -> None:
    op.drop_index("ix_source_events_received_at_utc", table_name="source_events")
    op.drop_column("source_events", "received_at_utc")
    op.drop_column("source_events", "payload_hash")
    op.drop_column("source_events", "schema_version")
    op.drop_column("source_events", "source_sequence")
    op.drop_column("source_events", "source_id")
