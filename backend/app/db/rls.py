"""Alembic helper for new tenant tables in the public schema."""

from sqlalchemy.engine import Connection


def force_tenant_rls(connection: Connection, table: str, tenant_predicate: str) -> None:
    """Use a migration-authored predicate covering plant_id and all tenant FKs.

    The predicate is trusted SQL from a revision, never application input.
    The migration transaction must also create the table.
    """
    if not tenant_predicate.strip():
        raise ValueError("A tenant ownership predicate is required")
    quote = connection.dialect.identifier_preparer.quote_identifier
    relation = f"public.{quote(table)}"
    scoped = (
        "(current_user = 'smartplant_worker' AND "
        "current_setting('smartplant.system_access', true) = 'on') OR "
        "(current_user IN ('smartplant_api','smartplant_worker','smartplant_migrator') "
        f"AND ({tenant_predicate}))"
    )
    connection.exec_driver_sql(f"ALTER TABLE {relation} ENABLE ROW LEVEL SECURITY")
    connection.exec_driver_sql(f"ALTER TABLE {relation} FORCE ROW LEVEL SECURITY")
    for name, mode in (("tenant_access", "PERMISSIVE"), ("tenant_guard", "RESTRICTIVE")):
        connection.exec_driver_sql(
            f"CREATE POLICY {name} ON {relation} AS {mode} FOR ALL "
            f"USING ({scoped}) WITH CHECK ({scoped})"
        )
