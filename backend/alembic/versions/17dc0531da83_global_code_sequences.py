"""Initialize global operational code sequences above all existing codes."""
from alembic import op
import sqlalchemy as sa

revision = "17dc0531da83"
down_revision = "00c861853e89"
branch_labels = None
depends_on = None

_CODES = (
    ("seq_case_code", "incident_cases", "case_code", "CS-", 1041),
    ("seq_action_code", "work_actions", "action_code", "ACT-", 1001),
    ("seq_evidence_code", "evidence_references", "evidence_code", "EVD-", 1001),
    ("seq_ehs_code", "ehs_incidents", "ehs_code", "EHS-", 2401),
    ("seq_mv_code", "energy_baselines_mv", "mv_code", "MV-", 1001),
    ("seq_handover_code", "shift_handovers", "handover_code", "HO-", 101),
    ("seq_alarm_id", "alarms", "id", "ALM-", 1001),
)


def upgrade():
    conn = op.get_bind()
    for seq, table, column, prefix, minimum in _CODES:
        # Transactional DDL, under the table's exclusive lock: only the migration
        # owner sees all historical codes. FORCE is restored before commit.
        conn.exec_driver_sql(f"ALTER TABLE public.{table} NO FORCE ROW LEVEL SECURITY")
        largest = conn.scalar(sa.text(
            f"SELECT max(substring({column} from :pattern)::numeric) FROM public.{table}"
        ), {"pattern": f"^{prefix}([0-9]+)$"})
        start = max(minimum, int(largest or 0) + 1)
        conn.exec_driver_sql(f"CREATE SEQUENCE public.{seq} START WITH {start}")
        for role in ("smartplant_api", "smartplant_worker"):
            if conn.scalar(sa.text("SELECT 1 FROM pg_roles WHERE rolname=:role"), {"role": role}):
                conn.exec_driver_sql(f"REVOKE UPDATE ON SEQUENCE public.{seq} FROM {role}")
        conn.exec_driver_sql(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")


def downgrade():
    for seq, *_ in _CODES:
        op.execute(f"DROP SEQUENCE public.{seq}")
