"""Persist the configured production evidence source mode."""
from alembic import op
import sqlalchemy as sa

revision = "a3b4c5d6e7f8"
down_revision = "95f3f1e"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("plants", sa.Column("production_source_mode", sa.String(16), nullable=True))
    op.execute("UPDATE plants SET production_source_mode = 'mes'")
    op.alter_column("plants", "production_source_mode", nullable=False)

def downgrade():
    op.drop_column("plants", "production_source_mode")
