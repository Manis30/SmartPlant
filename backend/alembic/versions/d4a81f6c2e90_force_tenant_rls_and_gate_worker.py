"""Force tenant RLS and restrict cross-plant access to the worker role.

Revision ID: d4a81f6c2e90
Revises: c9e1a5d73284
"""
from alembic import op
import sqlalchemy as sa

revision = "d4a81f6c2e90"
down_revision = "c9e1a5d73284"
branch_labels = None
depends_on = None

_SCOPE = "NULLIF(current_setting('smartplant.plant_id', true), '')"
_OIDC_ISSUER = "NULLIF(current_setting('smartplant.oidc_issuer', true), '')"
_OIDC_SUBJECT = "NULLIF(current_setting('smartplant.oidc_subject', true), '')"
_SERVICE_PREFIX = "NULLIF(current_setting('smartplant.service_prefix', true), '')"
_SERVICE_HASH = "NULLIF(current_setting('smartplant.service_hash', true), '')"
_WORKER = "(current_user = 'smartplant_worker' AND current_setting('smartplant.system_access', true) = 'on')"
_SCOPED_ROLE = "current_user IN ('smartplant_api', 'smartplant_worker', 'smartplant_migrator')"


def _tenant_predicate(table: str, columns: dict[str, bool], tenant_tables: set[str], inspector, quote) -> str | None:
    qtable = quote(table)
    if table == "plants":
        return f"{qtable}.id = {_SCOPE}"

    scope_conditions: list[str] = []
    anchors: list[str] = []
    if "plant_id" in columns:
        scope_conditions.append(f"{qtable}.plant_id = {_SCOPE}")
        anchors.append(f"{qtable}.plant_id IS NOT NULL")

    for foreign_key in inspector.get_foreign_keys(table, schema="public"):
        parent = foreign_key.get("referred_table")
        local_columns = foreign_key.get("constrained_columns") or []
        remote_columns = foreign_key.get("referred_columns") or []
        if parent not in tenant_tables:
            continue
        if len(local_columns) != 1 or len(remote_columns) != 1:
            raise RuntimeError(
                f"Cannot safely create tenant RLS for {table}: composite tenant foreign key to {parent}."
            )
        local, remote = map(quote, (local_columns[0], remote_columns[0]))
        qparent = quote(parent)
        exists = (
            f"EXISTS (SELECT 1 FROM public.{qparent} AS tenant_parent "
            f"WHERE tenant_parent.{remote} = {qtable}.{local} "
            f"AND tenant_parent.plant_id = {_SCOPE})"
        )
        if columns.get(local_columns[0], True):
            scope_conditions.append(f"({qtable}.{local} IS NULL OR {exists})")
        else:
            scope_conditions.append(exists)
        anchors.append(f"{qtable}.{local} IS NOT NULL")

    if not scope_conditions:
        return None
    anchor = " OR ".join(anchors)
    return f"({anchor}) AND ({' AND '.join(scope_conditions)})"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    quote = bind.dialect.identifier_preparer.quote
    extension_tables = set(bind.execute(sa.text(
        """
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = c.oid
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e'
        """
    )).scalars())
    tables = set(inspector.get_table_names(schema="public")) - extension_tables
    tenant_tables = {
        table for table in tables
        if "plant_id" in {column["name"] for column in inspector.get_columns(table, schema="public")}
    }

    for table in sorted(tables):
        columns = {
            column["name"]: column.get("nullable", True)
            for column in inspector.get_columns(table, schema="public")
        }
        predicate = _tenant_predicate(table, columns, tenant_tables, inspector, quote)
        if predicate is None:
            continue
        qtable = quote(table)
        if table == "identity_plant_entitlements":
            identity_lookup = (
                f"(current_user = 'smartplant_api' AND {qtable}.issuer = {_OIDC_ISSUER} "
                f"AND {qtable}.subject = {_OIDC_SUBJECT})"
            )
            predicate = f"({predicate}) OR ({identity_lookup})"
        elif table == "integration_service_accounts":
            service_lookup = (
                f"(current_user = 'smartplant_api' AND {qtable}.token_prefix = {_SERVICE_PREFIX} "
                f"AND {qtable}.token_hash = {_SERVICE_HASH})"
            )
            predicate = f"({predicate}) OR ({service_lookup})"
        scoped = f"({_WORKER}) OR (({_SCOPED_ROLE}) AND ({predicate}))"
        runtime_policy = quote(f"plant_scope_{table}")
        role_guard = quote(f"smartplant_role_guard_{table}")
        op.execute(sa.text(f"ALTER TABLE public.{qtable} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE public.{qtable} FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS {runtime_policy} ON public.{qtable}"))
        op.execute(sa.text(
            f"CREATE POLICY {runtime_policy} ON public.{qtable} "
            f"USING ({scoped}) WITH CHECK ({scoped})"
        ))
        # A restrictive policy keeps any separately-added permissive policy from
        # granting API sessions cross-plant access.
        op.execute(sa.text(f"DROP POLICY IF EXISTS {role_guard} ON public.{qtable}"))
        op.execute(sa.text(
            f"CREATE POLICY {role_guard} ON public.{qtable} AS RESTRICTIVE "
            f"USING ({scoped}) WITH CHECK ({scoped})"
        ))


def downgrade() -> None:
    raise RuntimeError(
        "This migration tightens tenant isolation. Downgrade is intentionally blocked; "
        "restore from a reviewed backup and retain the role-gated RLS policies."
    )
