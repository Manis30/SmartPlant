"""Record durable plant and case advisory-model budget reservations."""

import sqlalchemy as sa
from alembic import op

from app.db.rls import force_tenant_rls

revision = "6e47b19c8d32"
down_revision = "d6e7f8a9b0c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_budget_windows",
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("is_synthetic", sa.Boolean(), primary_key=True),
        sa.Column("scope_key", sa.String(36), primary_key=True),
        sa.Column("window_day_utc", sa.Date(), primary_key=True),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("reserved_tokens >= 0", name="ck_llm_budget_reserved_nonnegative"),
    )
    force_tenant_rls(
        op.get_bind(),
        "llm_budget_windows",
        "llm_budget_windows.plant_id = NULLIF(current_setting('smartplant.plant_id', true), '')",
    )


def downgrade() -> None:
    op.drop_table("llm_budget_windows")
