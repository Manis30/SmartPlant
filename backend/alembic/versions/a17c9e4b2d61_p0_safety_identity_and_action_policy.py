"""Add trusted clearance evidence, stable identities, and action executor roles.

Revision ID: a17c9e4b2d61
Revises: f8c2d6e410a7
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "a17c9e4b2d61"
down_revision: Union[str, None] = "f8c2d6e410a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("identity_plant_entitlements", sa.Column("employee_id", sa.String(length=16), nullable=True))
    op.create_foreign_key(
        "fk_identity_plant_entitlements_employee_id_employees",
        "identity_plant_entitlements",
        "employees",
        ["employee_id"],
        ["id"],
    )
    op.create_index("ix_identity_plant_entitlements_employee_id", "identity_plant_entitlements", ["employee_id"])

    op.add_column(
        "plant_action_policies",
        sa.Column("executor_roles", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.add_column("approvals", sa.Column("decided_by_issuer", sa.String(length=255), nullable=True))
    op.add_column("approvals", sa.Column("decided_by_subject", sa.String(length=255), nullable=True))
    op.add_column("work_actions", sa.Column("requested_by_issuer", sa.String(length=255), nullable=True))
    op.add_column("work_actions", sa.Column("requested_by_subject", sa.String(length=255), nullable=True))
    op.add_column("work_actions", sa.Column("assigned_executor_issuer", sa.String(length=255), nullable=True))
    op.add_column("work_actions", sa.Column("assigned_executor_subject", sa.String(length=255), nullable=True))
    op.add_column("audit_events", sa.Column("actor_issuer", sa.String(length=255), nullable=True))
    op.add_column("audit_events", sa.Column("actor_subject", sa.String(length=255), nullable=True))
    op.add_column("ehs_incidents", sa.Column("clearance_capa_reference", sa.String(length=200), nullable=True))
    op.add_column("ehs_incidents", sa.Column("reinspection_evidence_reference", sa.String(length=200), nullable=True))
    op.add_column("ehs_incidents", sa.Column("permit_reference", sa.String(length=200), nullable=True))
    op.add_column("ehs_incidents", sa.Column("cleared_by_issuer", sa.String(length=255), nullable=True))
    op.add_column("ehs_incidents", sa.Column("cleared_by_subject", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("ehs_incidents", "cleared_by_subject")
    op.drop_column("ehs_incidents", "cleared_by_issuer")
    op.drop_column("ehs_incidents", "permit_reference")
    op.drop_column("ehs_incidents", "reinspection_evidence_reference")
    op.drop_column("ehs_incidents", "clearance_capa_reference")
    op.drop_column("audit_events", "actor_subject")
    op.drop_column("audit_events", "actor_issuer")
    op.drop_column("work_actions", "assigned_executor_subject")
    op.drop_column("work_actions", "assigned_executor_issuer")
    op.drop_column("approvals", "decided_by_subject")
    op.drop_column("approvals", "decided_by_issuer")
    op.drop_column("plant_action_policies", "executor_roles")
    op.drop_column("work_actions", "requested_by_subject")
    op.drop_column("work_actions", "requested_by_issuer")
    op.drop_index("ix_identity_plant_entitlements_employee_id", table_name="identity_plant_entitlements")
    op.drop_constraint(
        "fk_identity_plant_entitlements_employee_id_employees",
        "identity_plant_entitlements",
        type_="foreignkey",
    )
    op.drop_column("identity_plant_entitlements", "employee_id")
