"""Track integration credential rotation lineage."""
from alembic import op
import sqlalchemy as sa

revision = "d6e7f8a9b0c1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("integration_service_accounts", sa.Column("rotated_from_id", sa.String(36), nullable=True))
    op.create_index("ix_integration_service_accounts_rotated_from", "integration_service_accounts", ["rotated_from_id"])

def downgrade():
    op.drop_index("ix_integration_service_accounts_rotated_from", table_name="integration_service_accounts")
    op.drop_column("integration_service_accounts", "rotated_from_id")
