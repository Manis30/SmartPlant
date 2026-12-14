"""Track the source and observation time of production line state."""
from alembic import op
import sqlalchemy as sa

revision = "00c861853e89"
down_revision = "e2b7c9041af3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("production_lines", sa.Column("state_source", sa.String(120)))
    op.add_column("production_lines", sa.Column("state_observed_at_utc", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("production_lines", "state_observed_at_utc")
    op.drop_column("production_lines", "state_source")
