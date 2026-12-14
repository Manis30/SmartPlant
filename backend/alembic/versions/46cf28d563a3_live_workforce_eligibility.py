"""Keep workforce evidence times and plant-specific skill requirements."""
from alembic import op
import sqlalchemy as sa

from app.db.rls import force_tenant_rls

revision = "46cf28d563a3"
down_revision = "36c3c61b9365"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("work_actions", sa.Column("required_skill_code", sa.String(64)))
    op.add_column("work_actions", sa.Column("requires_loto", sa.Boolean()))
    for name in ("last_shift_end_utc", "rest_hours_as_of_utc", "ot_week_as_of_utc"):
        op.add_column("employees", sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column("certifications", sa.Column("skill_code", sa.String(64)))
    op.add_column("certifications", sa.Column("expires_on_date", sa.Date()))
    op.create_table(
        "skill_definitions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("requires_certification", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("plant_id", "code"),
    )
    op.create_table(
        "asset_skill_requirements",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("asset_id", sa.String(32), sa.ForeignKey("utility_assets.id"), nullable=False),
        sa.Column("skill_definition_id", sa.Integer(), sa.ForeignKey("skill_definitions.id"), nullable=False),
        sa.Column("requires_loto", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("plant_id", "asset_id"),
    )
    scope = "NULLIF(current_setting('smartplant.plant_id', true), '')"
    force_tenant_rls(op.get_bind(), "skill_definitions", f"plant_id = {scope}")
    force_tenant_rls(op.get_bind(), "asset_skill_requirements", f"""
        asset_skill_requirements.plant_id = {scope}
        AND EXISTS (SELECT 1 FROM utility_assets a WHERE a.id = asset_skill_requirements.asset_id
                    AND a.plant_id = asset_skill_requirements.plant_id)
        AND EXISTS (SELECT 1 FROM skill_definitions s WHERE s.id = asset_skill_requirements.skill_definition_id
                    AND s.plant_id = asset_skill_requirements.plant_id)
    """)


def downgrade():
    op.drop_column("work_actions", "requires_loto")
    op.drop_column("work_actions", "required_skill_code")
    op.drop_table("asset_skill_requirements")
    op.drop_table("skill_definitions")
    op.drop_column("certifications", "expires_on_date")
    op.drop_column("certifications", "skill_code")
    for name in ("ot_week_as_of_utc", "rest_hours_as_of_utc", "last_shift_end_utc"):
        op.drop_column("employees", name)
