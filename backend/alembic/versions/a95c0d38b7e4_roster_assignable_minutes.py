"""Store customer-reported work capacity for bounded staffing scenarios."""
from alembic import op
import sqlalchemy as sa

revision = "a95c0d38b7e4"
down_revision = "fe25ab74c913"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vendors", sa.Column("capacity_observed_at_utc", sa.DateTime(timezone=True), nullable=True))
    op.add_column("employees", sa.Column("recovery_assignable_minutes", sa.Integer(), nullable=True))
    op.add_column("employees", sa.Column("recovery_capacity_as_of_utc", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_employee_recovery_capacity_observation", "employees",
        "(recovery_assignable_minutes IS NULL AND recovery_capacity_as_of_utc IS NULL) OR "
        "(recovery_assignable_minutes IS NOT NULL AND recovery_assignable_minutes BETWEEN 0 AND 1440 "
        "AND recovery_capacity_as_of_utc IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_column("vendors", "capacity_observed_at_utc")
    op.drop_constraint("ck_employee_recovery_capacity_observation", "employees", type_="check")
    op.drop_column("employees", "recovery_capacity_as_of_utc")
    op.drop_column("employees", "recovery_assignable_minutes")
