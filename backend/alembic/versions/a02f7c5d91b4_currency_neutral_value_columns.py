"""Rename currency-specific persisted value fields to plant-currency-neutral names."""
from typing import Sequence, Union

from alembic import op


revision: str = "a02f7c5d91b4"
down_revision: Union[str, None] = "f8c2d6e410a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_RENAMES = (
    ("tariff_schedules", "rate_inr_kwh", "rate_per_kwh"),
    ("maintenance_history_seed", "cost_inr", "cost"),
    ("production_orders", "revenue_per_hour_inr", "revenue_per_hour"),
    ("energy_baselines_mv", "est_inr", "est_cost"),
    ("energy_baselines_mv", "measured_savings_inr", "measured_savings"),
    ("workforce_candidate_evals", "est_ot_cost_inr", "est_ot_cost"),
)


def upgrade() -> None:
    for table, old_name, new_name in _RENAMES:
        op.alter_column(table, old_name, new_column_name=new_name)


def downgrade() -> None:
    for table, old_name, new_name in reversed(_RENAMES):
        op.alter_column(table, new_name, new_column_name=old_name)
