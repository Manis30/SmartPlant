"""Add plant-scoped machine identities for source event ingestion."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f8c2d6e410a7"
down_revision: Union[str, None] = "f67a91bc2e40"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "integration_service_accounts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("source_domain", sa.String(length=24), nullable=False),
        sa.Column("token_prefix", sa.String(length=24), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_by_role", sa.String(length=64), nullable=False),
        sa.Column("created_by_name", sa.String(length=120), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_prefix", name="uq_integration_service_account_prefix"),
    )
    op.create_index("ix_integration_service_accounts_plant_id", "integration_service_accounts", ["plant_id"])
    op.create_index("ix_integration_service_accounts_is_active", "integration_service_accounts", ["is_active"])
    op.create_index(
        "ix_integration_service_account_plant_scope",
        "integration_service_accounts",
        ["plant_id", "source_domain", "is_active"],
    )


def downgrade() -> None:
    op.drop_index("ix_integration_service_account_plant_scope", table_name="integration_service_accounts")
    op.drop_index("ix_integration_service_accounts_is_active", table_name="integration_service_accounts")
    op.drop_index("ix_integration_service_accounts_plant_id", table_name="integration_service_accounts")
    op.drop_table("integration_service_accounts")
