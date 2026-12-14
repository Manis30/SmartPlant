"""Record immutable MES line observations for production impact measurement."""
from alembic import op
import sqlalchemy as sa

from app.db.rls import force_tenant_rls

revision = "b7c1d2e3f4a5"
down_revision = "8eb751482c94"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "line_state_transitions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("line_id", sa.String(32), sa.ForeignKey("production_lines.id"), nullable=False),
        sa.Column("source_event_id", sa.String(36), sa.ForeignKey("source_events.id"), nullable=False),
        sa.Column("observed_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32)),
        sa.Column("units_per_hour_actual", sa.Float()),
        sa.Column("good_units_total", sa.BigInteger()),
        sa.Column("scrap_units_total", sa.BigInteger()),
        sa.Column("planned_stop", sa.Boolean()),
        sa.Column("stop_reason_code", sa.String(64)),
        sa.Column("quality_status", sa.String(32), nullable=False, server_default="good"),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_line_state_transitions_line_time", "line_state_transitions", ["plant_id", "line_id", "observed_at_utc"])
    op.create_index("uq_line_state_transitions_source", "line_state_transitions", ["plant_id", "source_event_id"], unique=True)
    force_tenant_rls(op.get_bind(), "line_state_transitions", "line_state_transitions.plant_id = NULLIF(current_setting('smartplant.plant_id', true), '')")


def downgrade():
    op.drop_table("line_state_transitions")
