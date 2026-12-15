"""Install the pinned LangGraph PostgreSQL checkpoint schema with worker-only tenant scope."""
from alembic import op

revision = "e917dc627b40"
down_revision = "0fd6b492a68e"
branch_labels = None
depends_on = None

_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.checkpoints (
            thread_id text NOT NULL REFERENCES public.incident_cases(id) ON DELETE CASCADE,
            checkpoint_ns text NOT NULL DEFAULT '', checkpoint_id text NOT NULL,
            parent_checkpoint_id text, type text, checkpoint jsonb NOT NULL,
            metadata jsonb NOT NULL DEFAULT '{}',
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        )
    """)
    op.execute("""
        CREATE TABLE public.checkpoint_blobs (
            thread_id text NOT NULL REFERENCES public.incident_cases(id) ON DELETE CASCADE,
            checkpoint_ns text NOT NULL DEFAULT '', channel text NOT NULL, version text NOT NULL,
            type text NOT NULL, blob bytea,
            PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
        )
    """)
    op.execute("""
        CREATE TABLE public.checkpoint_writes (
            thread_id text NOT NULL REFERENCES public.incident_cases(id) ON DELETE CASCADE,
            checkpoint_ns text NOT NULL DEFAULT '', checkpoint_id text NOT NULL, task_id text NOT NULL,
            task_path text NOT NULL DEFAULT '', idx integer NOT NULL, channel text NOT NULL, type text,
            blob bytea NOT NULL, PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
        )
    """)
    for table in _TABLES:
        predicate = f"""current_user = 'smartplant_worker' AND EXISTS (
            SELECT 1 FROM public.incident_cases AS owner_case
            WHERE owner_case.id = {table}.thread_id
              AND owner_case.plant_id = NULLIF(current_setting('smartplant.plant_id', true), '')
        )"""
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        for name, mode in (("tenant_access", "PERMISSIVE"), ("tenant_guard", "RESTRICTIVE")):
            op.execute(
                f"CREATE POLICY {name} ON public.{table} AS {mode} FOR ALL "
                f"USING ({predicate}) WITH CHECK ({predicate})"
            )
        op.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC")


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table, schema="public")
