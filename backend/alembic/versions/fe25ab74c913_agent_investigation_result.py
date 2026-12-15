"""Persist a structured Investigator report on its existing plant-scoped trace."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "fe25ab74c913"
down_revision = "e917dc627b40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_execution_runs", sa.Column("investigation_report", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("agent_execution_runs", "investigation_report")
