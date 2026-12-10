"""versioned plant action policies

Revision ID: c82f4a9e17d6
Revises: b6e21f4a90c3
Create Date: 2026-12-10
"""
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "c82f4a9e17d6"
down_revision: Union[str, None] = "b6e21f4a90c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DEFAULT_POLICIES = [
    ("notify_owner", 0, [], 0),
    ("open_or_correlate_case", 0, [], 0),
    ("record_evidence", 0, [], 0),
    ("create_pending_mv_record", 0, [], 0),
    ("schedule_recheck", 0, [], 0),
    ("tag_data_quality", 0, [], 0),
    ("reassign_followup", 1, [], 300),
    ("equipment_isolation", 3, ["Plant Head", "Maintenance Lead"], 0),
    ("overtime", 3, ["Plant Head", "Workforce Manager"], 0),
    ("reassignment", 2, ["Department Manager", "Workforce Manager"], 0),
    ("schedule_change", 3, ["Plant Head", "Energy Manager"], 0),
    ("vendor_dispatch", 3, ["Plant Head", "Workforce Manager"], 0),
    ("repair_downtime", 3, ["Plant Head", "Maintenance Lead"], 0),
    ("repair_execution", 3, ["Plant Head", "Maintenance Lead"], 0),
    ("ehs_clearance", 4, ["EHS Officer"], 0),
    ("ehs_hazard_clearance", 4, ["EHS Officer"], 0),
    ("plc_write", 4, [], 0),
    ("scada_control", 4, [], 0),
    ("interlock_override", 4, [], 0),
]


def upgrade() -> None:
    op.add_column("approvals", sa.Column("policy_version", sa.Integer(), nullable=True))
    op.create_table(
        "plant_action_policies",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("plant_id", sa.String(length=32), nullable=False),
        sa.Column("action_kind", sa.String(length=64), nullable=False),
        sa.Column("tier", sa.Integer(), nullable=False),
        sa.Column("approver_roles", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("undo_window_seconds", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("changed_by_role", sa.String(length=64), nullable=False),
        sa.Column("changed_by_name", sa.String(length=120), nullable=False),
        sa.Column("change_reason", sa.Text(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["plant_id"], ["plants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_plant_action_policies_plant_id", "plant_action_policies", ["plant_id"])
    op.create_index("ix_plant_action_policies_is_current", "plant_action_policies", ["is_current"])
    op.create_index(
        "uq_plant_action_policy_version", "plant_action_policies", ["plant_id", "action_kind", "version"], unique=True
    )
    op.create_index(
        "uq_plant_action_policy_current",
        "plant_action_policies",
        ["plant_id", "action_kind"],
        unique=True,
        postgresql_where=sa.text("is_current = true"),
    )

    conn = op.get_bind()
    plant_ids = [row[0] for row in conn.execute(sa.text("SELECT id FROM plants"))]
    policy_table = sa.table(
        "plant_action_policies",
        sa.column("id", sa.String),
        sa.column("plant_id", sa.String),
        sa.column("action_kind", sa.String),
        sa.column("tier", sa.Integer),
        sa.column("approver_roles", postgresql.JSONB),
        sa.column("undo_window_seconds", sa.Integer),
        sa.column("version", sa.Integer),
        sa.column("is_current", sa.Boolean),
        sa.column("changed_by_role", sa.String),
        sa.column("changed_by_name", sa.String),
        sa.column("change_reason", sa.Text),
        sa.column("created_at_utc", sa.DateTime(timezone=True)),
    )
    from datetime import datetime, timezone

    rows = []
    for plant_id in plant_ids:
        for action_kind, tier, approver_roles, undo_window in _DEFAULT_POLICIES:
            rows.append(
                {
                    "id": str(uuid.uuid4()),
                    "plant_id": plant_id,
                    "action_kind": action_kind,
                    "tier": tier,
                    "approver_roles": approver_roles,
                    "undo_window_seconds": undo_window,
                    "version": 1,
                    "is_current": True,
                    "changed_by_role": "System",
                    "changed_by_name": "Policy migration",
                    "change_reason": "Initial conservative plant autonomy policy.",
                    "created_at_utc": datetime.now(timezone.utc),
                }
            )
    if rows:
        op.bulk_insert(policy_table, rows)


def downgrade() -> None:
    op.drop_index("uq_plant_action_policy_current", table_name="plant_action_policies")
    op.drop_index("uq_plant_action_policy_version", table_name="plant_action_policies")
    op.drop_index("ix_plant_action_policies_is_current", table_name="plant_action_policies")
    op.drop_index("ix_plant_action_policies_plant_id", table_name="plant_action_policies")
    op.drop_table("plant_action_policies")
    op.drop_column("approvals", "policy_version")
