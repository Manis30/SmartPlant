"""Represent missing power and preliminary energy estimates as unavailable."""
from alembic import op

revision = "7492d4bea668"
down_revision = "69f6c32df8ac"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("production_lines", "current_kw", nullable=True, server_default=None)
    op.alter_column("energy_baselines_mv", "est_kwh", nullable=True, server_default=None)
    op.alter_column("energy_baselines_mv", "est_cost", nullable=True, server_default=None)
    # The historical live code has no trusted writer for current_kw.
    op.execute("ALTER TABLE production_lines NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE production_lines SET current_kw = NULL WHERE NOT is_synthetic")
    op.execute("ALTER TABLE production_lines FORCE ROW LEVEL SECURITY")
    for table in ("incident_cases", "energy_baselines_mv", "case_impact_ledger"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        UPDATE energy_baselines_mv AS mv SET est_kwh = NULL, est_cost = NULL
        FROM incident_cases AS c WHERE mv.case_id = c.id AND NOT c.is_synthetic
    """)
    op.execute("""
        UPDATE case_impact_ledger SET value_num = NULL, financial_value = NULL, currency_code = NULL,
            cost_basis = NULL, value_stage = 'unavailable', status = 'unavailable',
            unavailable_reason = 'Historical preliminary energy estimate lacks a reproducible measurement basis.'
        WHERE NOT is_synthetic AND value_stage = 'estimated' AND domain = 'energy'
    """)
    for table in ("case_impact_ledger", "energy_baselines_mv", "incident_cases"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Unavailable observations cannot be downgraded to fabricated numeric measurements.")
