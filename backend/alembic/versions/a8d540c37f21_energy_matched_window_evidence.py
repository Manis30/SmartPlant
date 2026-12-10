"""Persist authenticated matched meter/MES windows for energy M&V."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a8d540c37f21"
down_revision: Union[str, None] = "f07b9d24c1a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.create_table(
        "energy_mv_window_evidence",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("case_id", sa.String(length=36), sa.ForeignKey("incident_cases.id"), nullable=False),
        sa.Column("mv_id", sa.String(length=36), sa.ForeignKey("energy_baselines_mv.id"), nullable=False),
        sa.Column("line_id", sa.String(length=32), nullable=False),
        sa.Column("window_type", sa.String(length=16), nullable=False),
        sa.Column("window_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("meter_boundary_id", sa.String(length=48), nullable=True),
        sa.Column("meter_kwh", sa.Float(), nullable=True),
        sa.Column("meter_quality_flag", sa.String(length=24), nullable=True),
        sa.Column("meter_source_reference", sa.String(length=160), nullable=True),
        sa.Column("meter_service_account_id", sa.String(length=36), sa.ForeignKey("integration_service_accounts.id"), nullable=True),
        sa.Column("production_units", sa.Float(), nullable=True),
        sa.Column("production_quality_flag", sa.String(length=24), nullable=True),
        sa.Column("product_code", sa.String(length=64), nullable=True),
        sa.Column("shift_code", sa.String(length=32), nullable=True),
        sa.Column("production_rate_band", sa.String(length=32), nullable=True),
        sa.Column("production_source_reference", sa.String(length=160), nullable=True),
        sa.Column("production_service_account_id", sa.String(length=36), sa.ForeignKey("integration_service_accounts.id"), nullable=True),
        sa.Column("received_at_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("mv_id", "window_type", name="uq_energy_mv_window_type"),
    )
    op.create_index("ix_energy_mv_window_evidence_plant_id", "energy_mv_window_evidence", ["plant_id"])
    op.create_index("ix_energy_mv_window_evidence_case_id", "energy_mv_window_evidence", ["case_id"])
    op.create_index("ix_energy_mv_window_evidence_mv_id", "energy_mv_window_evidence", ["mv_id"])
    op.create_index("ix_energy_mv_window_evidence_line_id", "energy_mv_window_evidence", ["line_id"])
    op.create_index("ix_energy_mv_window_plant_case", "energy_mv_window_evidence", ["plant_id", "case_id"])


def downgrade() -> None:
    op.drop_index("ix_energy_mv_window_plant_case", table_name="energy_mv_window_evidence")
    op.drop_index("ix_energy_mv_window_evidence_line_id", table_name="energy_mv_window_evidence")
    op.drop_index("ix_energy_mv_window_evidence_mv_id", table_name="energy_mv_window_evidence")
    op.drop_index("ix_energy_mv_window_evidence_case_id", table_name="energy_mv_window_evidence")
    op.drop_index("ix_energy_mv_window_evidence_plant_id", table_name="energy_mv_window_evidence")
    op.drop_table("energy_mv_window_evidence")
