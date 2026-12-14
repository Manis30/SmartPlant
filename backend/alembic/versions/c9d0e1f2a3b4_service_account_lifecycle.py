"""Track expiry and last use for integration credentials."""
from alembic import op
import sqlalchemy as sa

revision = "c9d0e1f2a3b4"
down_revision = "b7c1d2e3f4a5"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("integration_service_accounts", sa.Column("expires_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("integration_service_accounts", sa.Column("last_used_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE integration_service_accounts SET expires_at_utc = created_at_utc + interval '90 days' WHERE expires_at_utc IS NULL")
    op.alter_column("integration_service_accounts", "expires_at_utc", nullable=False)


def downgrade():
    op.drop_column("integration_service_accounts", "last_used_at_utc")
    op.drop_column("integration_service_accounts", "expires_at_utc")
