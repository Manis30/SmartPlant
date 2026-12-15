"""Store site-supplied permit expiry timestamps."""
from alembic import op
import sqlalchemy as sa

revision = "0fd6b492a68e"
down_revision = "6e47b19c8d32"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("permit_to_work_statuses", sa.Column("expires_at_utc", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_ptw_plant_active_expiry", "permit_to_work_statuses", ["plant_id", "expires_at_utc"],
        postgresql_where=sa.text("status = 'active' AND expires_at_utc IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_ptw_plant_active_expiry", table_name="permit_to_work_statuses")
    op.drop_column("permit_to_work_statuses", "expires_at_utc")
