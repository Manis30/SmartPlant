"""Persist explicit synthetic or live operating mode."""
from alembic import op
import sqlalchemy as sa

revision = "e1f2a3b4c5d6"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("plants", sa.Column("operating_mode", sa.String(24), nullable=True))
    op.execute("UPDATE plants SET operating_mode = CASE WHEN is_synthetic THEN 'synthetic_development' ELSE 'live_evaluation' END")
    op.alter_column("plants", "operating_mode", nullable=False)

def downgrade():
    op.drop_column("plants", "operating_mode")
