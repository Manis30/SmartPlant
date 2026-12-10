"""Consolidate plant personas into workforce, supervisor, and manager roles."""
from typing import Sequence, Union

from alembic import op


revision: str = "c184e9a2d730"
down_revision: Union[str, None] = "b1c48d2e7a90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_ROLE_MAP = """
CASE role_name
    WHEN 'Shift Lead' THEN 'Production Line Supervisor'
    WHEN 'Maintenance Lead' THEN 'Production Line Supervisor'
    WHEN 'Energy Manager' THEN 'Production Line Supervisor'
    WHEN 'EHS Officer' THEN 'Production Line Supervisor'
    WHEN 'Department Manager' THEN 'Production Line Supervisor'
    WHEN 'Workforce Manager' THEN 'Workforce Coordinator'
    WHEN 'Plant Head' THEN 'Plant Manager'
    WHEN 'System Administrator' THEN 'Plant Manager'
    ELSE role_name
END
"""


def upgrade() -> None:
    # Preserve historical audit actors and action snapshots. Legacy identities that
    # had system-admin-only authority must be re-provisioned outside the app.
    op.execute(
        """
        UPDATE identity_plant_entitlements
        SET is_active = false, role = NULL, updated_at_utc = now()
        WHERE role = 'System Administrator'
        """
    )
    op.execute(
        """
        UPDATE identity_plant_entitlements
        SET role = CASE role
            WHEN 'Shift Lead' THEN 'Production Line Supervisor'
            WHEN 'Maintenance Lead' THEN 'Production Line Supervisor'
            WHEN 'Energy Manager' THEN 'Production Line Supervisor'
            WHEN 'EHS Officer' THEN 'Production Line Supervisor'
            WHEN 'Department Manager' THEN 'Production Line Supervisor'
            WHEN 'Workforce Manager' THEN 'Workforce Coordinator'
            WHEN 'Plant Head' THEN 'Plant Manager'
            ELSE role END,
            updated_at_utc = now()
        WHERE role IN ('Shift Lead','Maintenance Lead','Energy Manager','EHS Officer','Department Manager','Workforce Manager','Plant Head')
        """
    )
    op.execute(
        """
        UPDATE app_users
        SET role = CASE role
            WHEN 'Shift Lead' THEN 'Production Line Supervisor'
            WHEN 'Maintenance Lead' THEN 'Production Line Supervisor'
            WHEN 'Energy Manager' THEN 'Production Line Supervisor'
            WHEN 'EHS Officer' THEN 'Production Line Supervisor'
            WHEN 'Department Manager' THEN 'Production Line Supervisor'
            WHEN 'Workforce Manager' THEN 'Workforce Coordinator'
            WHEN 'Plant Head' THEN 'Plant Manager'
            ELSE role END
        WHERE role IN ('Shift Lead','Maintenance Lead','Energy Manager','EHS Officer','Department Manager','Workforce Manager','Plant Head')
        """
    )
    op.execute("DELETE FROM app_users WHERE role = 'System Administrator'")
    op.execute(
        """
        WITH duplicates AS (
            SELECT id, row_number() OVER (PARTITION BY plant_id, role ORDER BY id) AS ordinal
            FROM app_users
        )
        DELETE FROM app_users AS user_row
        USING duplicates
        WHERE user_row.id = duplicates.id AND duplicates.ordinal > 1
        """
    )

    # Current policies and operational recipient sets use canonical role names.
    for table, column in (
        ("plant_action_policies", "approver_roles"),
        ("approvals", "required_roles"),
        ("notifications", "target_roles"),
    ):
        op.execute(
            f"""
            UPDATE {table} AS row_data
            SET {column} = (
                SELECT COALESCE(jsonb_agg(DISTINCT to_jsonb({_ROLE_MAP.replace('role_name', 'role_value')})), '[]'::jsonb)
                FROM jsonb_array_elements_text(row_data.{column}) AS roles_in(role_value)
            )
            WHERE row_data.{column} IS NOT NULL
            """
        )

    for table, column in (
        ("incident_cases", "owner_role"),
        ("action_commitments", "owner_role"),
        ("utility_assets", "owner_role"),
    ):
        op.execute(
            f"""
            UPDATE {table}
            SET {column} = {_ROLE_MAP.replace('role_name', column)}
            WHERE {column} IN ('Shift Lead','Maintenance Lead','Energy Manager','EHS Officer','Department Manager','Workforce Manager','Plant Head','System Administrator')
            """
        )

    op.execute("DELETE FROM app_role_permissions")
    op.execute(
        """
        INSERT INTO app_role_permissions
            (plant_id, role, ui_group, approval_level, can_approve, can_execute_actions, can_edit_config, allowed_screens)
        SELECT id, 'Workforce Coordinator', 'Workforce', 0, true, true, false,
               '["operations","incident","workforce","actions","handover"]'::jsonb
        FROM plants
        UNION ALL
        SELECT id, 'Production Line Supervisor', 'Supervisor', 1, true, true, false,
               '["operations","incident","actions","recovery","energy","workforce","ehs","handover"]'::jsonb
        FROM plants
        UNION ALL
        SELECT id, 'Plant Manager', 'Manager', 2, true, true, true,
               '["operations","incident","actions","recovery","energy","workforce","ehs","handover","admin"]'::jsonb
        FROM plants
        """
    )


def downgrade() -> None:
    raise RuntimeError("Three-persona consolidation is not safely reversible; restore from a pre-migration backup.")
