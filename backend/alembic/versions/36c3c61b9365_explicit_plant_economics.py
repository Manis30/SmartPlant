"""Require explicit economics and units when provisioning a plant."""
from alembic import op

revision = "36c3c61b9365"
down_revision = "23c5643bc040"
branch_labels = None
depends_on = None


def upgrade():
    for column in ("currency_code", "currency_symbol", "unit_system", "overtime_hourly_rate"):
        op.alter_column("plants", column, server_default=None)


def downgrade():
    op.alter_column("plants", "currency_code", server_default="INR")
    op.alter_column("plants", "currency_symbol", server_default="₹")
    op.alter_column("plants", "unit_system", server_default="metric")
    op.alter_column("plants", "overtime_hourly_rate", server_default="380")
