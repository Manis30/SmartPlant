"""Persist two-person-confirmed manual production observations."""
from alembic import op
import sqlalchemy as sa
from app.db.rls import force_tenant_rls

revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table(
        "manual_production_observations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("case_id", sa.String(36), sa.ForeignKey("incident_cases.id"), nullable=False),
        sa.Column("line_id", sa.String(32), sa.ForeignKey("production_lines.id"), nullable=False),
        sa.Column("observed_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("good_units_total", sa.BigInteger()),
        sa.Column("scrap_units_total", sa.BigInteger()),
        sa.Column("recorded_by_issuer", sa.String(255)),
        sa.Column("recorded_by_subject", sa.String(255)),
        sa.Column("confirmed_by_issuer", sa.String(255)),
        sa.Column("confirmed_by_subject", sa.String(255)),
        sa.Column("confirmation_status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    force_tenant_rls(op.get_bind(), "manual_production_observations", "manual_production_observations.plant_id = NULLIF(current_setting('smartplant.plant_id', true), '')")

def downgrade():
    op.drop_table("manual_production_observations")
