"""Persist bounded, plant-scoped recovery verification windows."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.db.rls import force_tenant_rls

revision = "8eb751482c94"
down_revision = "7492d4bea668"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "recovery_verification_windows",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("case_id", sa.String(36), sa.ForeignKey("incident_cases.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("started_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_checked_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at_utc", sa.DateTime(timezone=True)),
        sa.Column("max_gap_seconds", sa.Integer(), nullable=False),
        sa.Column("checks", JSONB(), nullable=False),
    )
    op.create_index("uq_recovery_window_active", "recovery_verification_windows", ["case_id"],
                    unique=True, postgresql_where=sa.text("status = 'observing'"))
    op.create_index("ix_recovery_windows_case_start", "recovery_verification_windows", ["case_id", "started_at_utc"])
    force_tenant_rls(op.get_bind(), "recovery_verification_windows", """
        recovery_verification_windows.plant_id = NULLIF(current_setting('smartplant.plant_id', true), '')
        AND EXISTS (SELECT 1 FROM incident_cases c WHERE c.id = recovery_verification_windows.case_id
                    AND c.plant_id = recovery_verification_windows.plant_id)
    """)


def downgrade():
    op.drop_table("recovery_verification_windows")
