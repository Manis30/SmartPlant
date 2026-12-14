"""Record accountable shift-handover acknowledgement."""
from alembic import op
import sqlalchemy as sa

revision = "d0e1f2a3b4c5"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("shift_handovers", sa.Column("acknowledged_at_utc", sa.DateTime(timezone=True)))
    op.add_column("shift_handovers", sa.Column("acknowledged_by_issuer", sa.String(255)))
    op.add_column("shift_handovers", sa.Column("acknowledged_by_subject", sa.String(255)))

def downgrade():
    op.drop_column("shift_handovers", "acknowledged_by_subject")
    op.drop_column("shift_handovers", "acknowledged_by_issuer")
    op.drop_column("shift_handovers", "acknowledged_at_utc")
