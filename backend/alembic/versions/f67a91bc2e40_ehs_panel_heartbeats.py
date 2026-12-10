"""Track read-only EHS panel connectivity heartbeats.

Revision ID: f67a91bc2e40
Revises: e1f6a4c8d320
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f67a91bc2e40"
down_revision: Union[str, None] = "e1f6a4c8d320"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ehs_panel_heartbeats",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("panel_id", sa.String(length=64), nullable=False),
        sa.Column("zone_id", sa.String(length=32), sa.ForeignKey("zones.id"), nullable=False),
        sa.Column("reported_state", sa.String(length=24), nullable=False),
        sa.Column("source_id", sa.String(length=120), nullable=False),
        sa.Column("source_sequence", sa.BigInteger(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("source_ts_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plant_id", "panel_id", name="uq_ehs_panel_heartbeat_plant_panel"),
    )
    op.create_index("ix_ehs_panel_heartbeats_plant_id", "ehs_panel_heartbeats", ["plant_id"])
    op.create_index("ix_ehs_panel_heartbeat_plant_last_seen", "ehs_panel_heartbeats", ["plant_id", "last_seen_at_utc"])


def downgrade() -> None:
    op.drop_index("ix_ehs_panel_heartbeat_plant_last_seen", table_name="ehs_panel_heartbeats")
    op.drop_index("ix_ehs_panel_heartbeats_plant_id", table_name="ehs_panel_heartbeats")
    op.drop_table("ehs_panel_heartbeats")
