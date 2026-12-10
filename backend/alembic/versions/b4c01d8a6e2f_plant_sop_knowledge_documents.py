"""Add versioned plant SOP knowledge for citation-based case memory."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b4c01d8a6e2f"
down_revision: Union[str, None] = "a8d540c37f21"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.create_table(
        "plant_knowledge_documents",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("document_code", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("domain", sa.String(length=24), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source_reference", sa.String(length=240), nullable=False),
        sa.Column("effective_from_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_to_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by_role", sa.String(length=64), nullable=False),
        sa.Column("created_by_name", sa.String(length=120), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("plant_id", "document_code", "version", name="uq_plant_knowledge_document_version"),
    )
    op.create_index("ix_plant_knowledge_documents_plant_id", "plant_knowledge_documents", ["plant_id"])
    op.create_index("ix_plant_knowledge_documents_domain", "plant_knowledge_documents", ["domain"])
    op.create_index("ix_plant_knowledge_active_domain", "plant_knowledge_documents", ["plant_id", "domain", "is_active"])


def downgrade() -> None:
    op.drop_index("ix_plant_knowledge_active_domain", table_name="plant_knowledge_documents")
    op.drop_index("ix_plant_knowledge_documents_domain", table_name="plant_knowledge_documents")
    op.drop_index("ix_plant_knowledge_documents_plant_id", table_name="plant_knowledge_documents")
    op.drop_table("plant_knowledge_documents")
