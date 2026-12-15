"""Add asset scope and source-attested LOTO state to the read-only permit mirror."""
from alembic import op
import sqlalchemy as sa

revision = "b6ad19c87f23"
down_revision = "a95c0d38b7e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("permit_to_work_statuses", sa.Column("asset_id", sa.String(32), nullable=True))
    op.add_column("permit_to_work_statuses", sa.Column("loto_state", sa.String(24), nullable=True))
    op.add_column("permit_to_work_statuses", sa.Column("loto_observed_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_permit_loto_observation", "permit_to_work_statuses",
        "(loto_state IS NULL AND loto_observed_at_utc IS NULL) OR "
        "(loto_state IS NOT NULL AND loto_state IN ('verified_applied','released','unknown') "
        "AND loto_observed_at_utc IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_permit_loto_observation", "permit_to_work_statuses", type_="check")
    for field in ("loto_observed_at_utc", "loto_state", "asset_id"):
        op.drop_column("permit_to_work_statuses", field)
