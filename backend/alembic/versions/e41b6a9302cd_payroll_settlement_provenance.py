"""Store authenticated aggregate payroll settlements for completed actions."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e41b6a9302cd"
down_revision: Union[str, None] = "d9a4c71e2f60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "payroll_settlements",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("case_id", sa.String(length=36), sa.ForeignKey("incident_cases.id"), nullable=False),
        sa.Column("action_code", sa.String(length=32), nullable=False),
        sa.Column("settlement_id", sa.String(length=128), nullable=False),
        sa.Column("settled_hours", sa.Float(), nullable=False),
        sa.Column("settled_cost", sa.Float(), nullable=False),
        sa.Column("currency_code", sa.String(length=8), nullable=False),
        sa.Column("source_reference", sa.String(length=160), nullable=False),
        sa.Column("settled_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("service_account_id", sa.String(length=36), sa.ForeignKey("integration_service_accounts.id"), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("plant_id", "settlement_id", name="uq_payroll_settlement_plant_id"),
    )
    op.create_index("ix_payroll_settlements_plant_id", "payroll_settlements", ["plant_id"])
    op.create_index("ix_payroll_settlements_case_id", "payroll_settlements", ["case_id"])
    op.create_index("ix_payroll_settlements_action_code", "payroll_settlements", ["action_code"])


def downgrade() -> None:
    op.drop_index("ix_payroll_settlements_action_code", table_name="payroll_settlements")
    op.drop_index("ix_payroll_settlements_case_id", table_name="payroll_settlements")
    op.drop_index("ix_payroll_settlements_plant_id", table_name="payroll_settlements")
    op.drop_table("payroll_settlements")
