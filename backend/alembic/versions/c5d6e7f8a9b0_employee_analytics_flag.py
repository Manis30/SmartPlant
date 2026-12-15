"""Add explicit workforce analytics privacy switch."""
from alembic import op
import sqlalchemy as sa

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("plants", sa.Column("employee_analytics_enabled", sa.Boolean(), nullable=True))
    op.execute("UPDATE plants SET employee_analytics_enabled = is_synthetic")
    op.alter_column("plants", "employee_analytics_enabled", nullable=False)

def downgrade():
    op.drop_column("plants", "employee_analytics_enabled")
