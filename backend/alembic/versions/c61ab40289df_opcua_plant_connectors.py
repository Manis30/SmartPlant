"""add per-plant read-only OPC UA connector registry

Revision ID: c61ab40289df
Revises: a7d5c901e824
Create Date: 2026-12-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c61ab40289df"
down_revision: Union[str, None] = "a7d5c901e824"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.create_table(
        "plant_connectors",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("plant_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("connector_type", sa.String(length=32), nullable=False),
        sa.Column("endpoint_url", sa.String(length=512), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("poll_interval_seconds", sa.Integer(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("security_policy", sa.String(length=64), nullable=False),
        sa.Column("security_mode", sa.String(length=24), nullable=False),
        sa.Column("username_env_var", sa.String(length=96), nullable=True),
        sa.Column("password_env_var", sa.String(length=96), nullable=True),
        sa.Column("client_certificate_env_var", sa.String(length=96), nullable=True),
        sa.Column("private_key_env_var", sa.String(length=96), nullable=True),
        sa.Column("server_certificate_env_var", sa.String(length=96), nullable=True),
        sa.Column("next_poll_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempt_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("health_status", sa.String(length=24), nullable=False),
        sa.Column("last_error_category", sa.String(length=64), nullable=True),
        sa.Column("updated_by_role", sa.String(length=64), nullable=False),
        sa.Column("updated_by_name", sa.String(length=120), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["plant_id"], ["plants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_plant_connectors_plant_id", "plant_connectors", ["plant_id"], unique=False)
    op.create_index("ix_plant_connectors_enabled", "plant_connectors", ["enabled"], unique=False)
    op.create_index("ix_plant_connectors_next_poll_at_utc", "plant_connectors", ["next_poll_at_utc"], unique=False)
    op.create_index("uq_plant_connector_name", "plant_connectors", ["plant_id", "name"], unique=True)
    op.add_column("tag_mappings", sa.Column("connector_id", sa.String(length=36), nullable=True))
    op.create_foreign_key(
        "fk_tag_mappings_connector_id_plant_connectors",
        "tag_mappings",
        "plant_connectors",
        ["connector_id"],
        ["id"],
    )
    op.create_index("ix_tag_mappings_connector_id", "tag_mappings", ["connector_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_tag_mappings_connector_id", table_name="tag_mappings")
    op.drop_constraint("fk_tag_mappings_connector_id_plant_connectors", "tag_mappings", type_="foreignkey")
    op.drop_column("tag_mappings", "connector_id")
    op.drop_index("uq_plant_connector_name", table_name="plant_connectors")
    op.drop_index("ix_plant_connectors_next_poll_at_utc", table_name="plant_connectors")
    op.drop_index("ix_plant_connectors_enabled", table_name="plant_connectors")
    op.drop_index("ix_plant_connectors_plant_id", table_name="plant_connectors")
    op.drop_table("plant_connectors")
