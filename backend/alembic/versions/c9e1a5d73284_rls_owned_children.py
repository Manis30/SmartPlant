"""Extend PostgreSQL tenant policies through owned parent records.

Revision ID: c9e1a5d73284
Revises: c8a4d1f7302b
"""
from alembic import op
import sqlalchemy as sa

revision = "c9e1a5d73284"
down_revision = "c8a4d1f7302b"
branch_labels = None
depends_on = None
_SYSTEM = "current_setting('smartplant.system_access', true) = 'on'"
_SCOPE = "NULLIF(current_setting('smartplant.plant_id', true), '')"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    all_tables = set(inspector.get_table_names(schema="public"))
    plant_owned = {
        table for table in all_tables
        if "plant_id" in {column["name"] for column in inspector.get_columns(table, schema="public")}
    }
    for table in sorted(all_tables - plant_owned):
        for foreign_key in inspector.get_foreign_keys(table, schema="public"):
            parent = foreign_key.get("referred_table")
            local_columns = foreign_key.get("constrained_columns") or []
            remote_columns = foreign_key.get("referred_columns") or []
            if parent not in plant_owned or len(local_columns) != 1 or len(remote_columns) != 1 or remote_columns[0] != "id":
                continue
            local, remote = map(quote, (local_columns[0], remote_columns[0]))
            qtable, qparent = map(quote, (table, parent))
            policy = quote(f"plant_scope_{table}")
            condition = (
                f"EXISTS (SELECT 1 FROM public.{qparent} AS tenant_parent "
                f"WHERE tenant_parent.{remote} = {qtable}.{local} AND tenant_parent.plant_id = {_SCOPE})"
            )
            expression = f"({_SYSTEM}) OR ({condition})"
            op.execute(sa.text(f"ALTER TABLE public.{qtable} ENABLE ROW LEVEL SECURITY"))
            op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
            op.execute(sa.text(
                f"CREATE POLICY {policy} ON public.{qtable} "
                f"USING ({expression}) WITH CHECK ({expression})"
            ))
            break


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    all_tables = set(inspector.get_table_names(schema="public"))
    plant_owned = {
        table for table in all_tables
        if "plant_id" in {column["name"] for column in inspector.get_columns(table, schema="public")}
    }
    for table in sorted(all_tables - plant_owned):
        for foreign_key in inspector.get_foreign_keys(table, schema="public"):
            if foreign_key.get("referred_table") not in plant_owned:
                continue
            qtable = quote(table)
            policy = quote(f"plant_scope_{table}")
            op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
            op.execute(sa.text(f"ALTER TABLE public.{qtable} DISABLE ROW LEVEL SECURITY"))
            break
