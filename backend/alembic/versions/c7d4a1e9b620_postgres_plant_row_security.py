"""Enable PostgreSQL row policies for plant-owned records.

Revision ID: c7d4a1e9b620
Revises: b4c01d8a6e2f
"""
from alembic import op
import sqlalchemy as sa

revision = "c7d4a1e9b620"
down_revision = "b4c01d8a6e2f"
branch_labels = None
depends_on = None

# These directories are read during identity discovery before a plant scope has
# been established. Their API lookups are separately constrained by subject or
# opaque token prefix, and Plant is a directory filtered by the API entitlement.
_AUTH_DIRECTORY_TABLES = {"plants", "identity_plant_entitlements", "integration_service_accounts"}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    for table in inspector.get_table_names(schema="public"):
        if table in _AUTH_DIRECTORY_TABLES:
            continue
        columns = {column["name"] for column in inspector.get_columns(table, schema="public")}
        if "plant_id" not in columns:
            continue
        qtable = quote(table)
        policy = quote(f"plant_scope_{table}")
        scope = "NULLIF(current_setting('smartplant.plant_id', true), '')"
        op.execute(sa.text(f"ALTER TABLE public.{qtable} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
        op.execute(sa.text(
            f"CREATE POLICY {policy} ON public.{qtable} "
            f"USING (plant_id = {scope}) WITH CHECK (plant_id = {scope})"
        ))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    for table in inspector.get_table_names(schema="public"):
        if table in _AUTH_DIRECTORY_TABLES:
            continue
        columns = {column["name"] for column in inspector.get_columns(table, schema="public")}
        if "plant_id" not in columns:
            continue
        qtable = quote(table)
        policy = quote(f"plant_scope_{table}")
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
        op.execute(sa.text(f"ALTER TABLE public.{qtable} DISABLE ROW LEVEL SECURITY"))
