"""Track customer agreement and evidence for line KPI baselines."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b1c48d2e7a90"
down_revision: Union[str, None] = "a02f7c5d91b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("line_baseline_sec", sa.Column("agreement_status", sa.String(length=24), nullable=False, server_default="unreviewed"))
    op.add_column("line_baseline_sec", sa.Column("baseline_source", sa.String(length=120), nullable=False, server_default="unverified"))
    op.add_column("line_baseline_sec", sa.Column("evidence_reference", sa.String(length=512), nullable=True))
    op.add_column("line_baseline_sec", sa.Column("customer_agreed_by", sa.String(length=120), nullable=True))
    op.add_column("line_baseline_sec", sa.Column("customer_agreed_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("line_baseline_sec", sa.Column("effective_from_utc", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        """
        UPDATE line_baseline_sec AS baseline
        SET agreement_status = CASE WHEN plant.is_synthetic THEN 'synthetic_demo' ELSE 'unreviewed' END,
            baseline_source = CASE WHEN plant.is_synthetic THEN 'synthetic_seed' ELSE 'preexisting_unverified' END
        FROM plants AS plant
        WHERE plant.id = baseline.plant_id
        """
    )


def downgrade() -> None:
    op.drop_column("line_baseline_sec", "effective_from_utc")
    op.drop_column("line_baseline_sec", "customer_agreed_at_utc")
    op.drop_column("line_baseline_sec", "customer_agreed_by")
    op.drop_column("line_baseline_sec", "evidence_reference")
    op.drop_column("line_baseline_sec", "baseline_source")
    op.drop_column("line_baseline_sec", "agreement_status")
