"""Persist advisory manual shift issue reports."""
from alembic import op
import sqlalchemy as sa
from app.db.rls import force_tenant_rls

revision = "f2a3b4c5d6e7"
down_revision = "e1f2a3b4c5d6"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table(
        "manual_issue_reports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("location", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("line_id", sa.String(32)),
        sa.Column("asset_id", sa.String(32)),
        sa.Column("reported_by_issuer", sa.String(255)),
        sa.Column("reported_by_subject", sa.String(255)),
        sa.Column("status", sa.String(24), nullable=False, server_default="reported"),
        sa.Column("reported_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    force_tenant_rls(op.get_bind(), "manual_issue_reports", "manual_issue_reports.plant_id = NULLIF(current_setting('smartplant.plant_id', true), '')")

def downgrade():
    op.drop_table("manual_issue_reports")
