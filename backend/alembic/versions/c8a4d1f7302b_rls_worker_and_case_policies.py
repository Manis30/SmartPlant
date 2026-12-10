"""Add trusted worker access and case-owned PostgreSQL row policies.

Revision ID: c8a4d1f7302b
Revises: c7d4a1e9b620
"""
from alembic import op
import sqlalchemy as sa

revision = "c8a4d1f7302b"
down_revision = "c7d4a1e9b620"
branch_labels = None
depends_on = None

_AUTH_DIRECTORY_TABLES = {"plants", "identity_plant_entitlements", "integration_service_accounts"}
_SCOPE = "NULLIF(current_setting('smartplant.plant_id', true), '')"
_SYSTEM = "current_setting('smartplant.system_access', true) = 'on'"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    for table in inspector.get_table_names(schema="public"):
        if table in _AUTH_DIRECTORY_TABLES:
            continue
        columns = {column["name"] for column in inspector.get_columns(table, schema="public")}
        if "plant_id" in columns:
            condition = f"plant_id = {_SCOPE}"
        elif "case_id" in columns and "incident_cases" in inspector.get_table_names(schema="public"):
            condition = (
                "EXISTS (SELECT 1 FROM public.incident_cases AS tenant_case "
                f"WHERE tenant_case.id = {quote(table)}.case_id AND tenant_case.plant_id = {_SCOPE})"
            )
        else:
            continue
        qtable = quote(table)
        policy = quote(f"plant_scope_{table}")
        op.execute(sa.text(f"ALTER TABLE public.{qtable} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
        expression = f"({_SYSTEM}) OR ({condition})"
        op.execute(sa.text(
            f"CREATE POLICY {policy} ON public.{qtable} "
            f"USING ({expression}) WITH CHECK ({expression})"
        ))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    for table in inspector.get_table_names(schema="public"):
        if table in _AUTH_DIRECTORY_TABLES:
            continue
        columns = {column["name"] for column in inspector.get_columns(table, schema="public")}
        qtable = quote(table)
        policy = quote(f"plant_scope_{table}")
        if "plant_id" in columns:
            op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
            scope = f"plant_id = {_SCOPE}"
            op.execute(sa.text(
                f"CREATE POLICY {policy} ON public.{qtable} USING ({scope}) WITH CHECK ({scope})"
            ))
        elif "case_id" in columns:
            op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON public.{qtable}"))
            op.execute(sa.text(f"ALTER TABLE public.{qtable} DISABLE ROW LEVEL SECURITY"))
