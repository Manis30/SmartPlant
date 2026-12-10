"""Mirror permit-to-work lifecycle status without granting safety clearance."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f07b9d24c1a3"
down_revision: Union[str, None] = "e41b6a9302cd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.create_table(
        "permit_to_work_statuses",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("permit_id", sa.String(length=96), nullable=False),
        sa.Column("case_id", sa.String(length=36), sa.ForeignKey("incident_cases.id"), nullable=True),
        sa.Column("zone_id", sa.String(length=32), sa.ForeignKey("zones.id"), nullable=True),
        sa.Column("line_id", sa.String(length=32), nullable=True),
        sa.Column("permit_type", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("source_reference", sa.String(length=160), nullable=False),
        sa.Column("source_updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("service_account_id", sa.String(length=36), sa.ForeignKey("integration_service_accounts.id"), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("received_at_utc", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("plant_id", "permit_id", name="uq_ptw_plant_permit"),
    )
    op.create_index("ix_permit_to_work_statuses_plant_id", "permit_to_work_statuses", ["plant_id"])
    op.create_index("ix_permit_to_work_statuses_case_id", "permit_to_work_statuses", ["case_id"])
    op.create_index("ix_permit_to_work_statuses_line_id", "permit_to_work_statuses", ["line_id"])
    op.create_index("ix_ptw_plant_case_status", "permit_to_work_statuses", ["plant_id", "case_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_ptw_plant_case_status", table_name="permit_to_work_statuses")
    op.drop_index("ix_permit_to_work_statuses_line_id", table_name="permit_to_work_statuses")
    op.drop_index("ix_permit_to_work_statuses_case_id", table_name="permit_to_work_statuses")
    op.drop_index("ix_permit_to_work_statuses_plant_id", table_name="permit_to_work_statuses")
    op.drop_table("permit_to_work_statuses")
