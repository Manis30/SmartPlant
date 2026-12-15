"""Add missing SQLAlchemy model column indexes to align Alembic schema with ORM metadata."""
from alembic import op

revision = "f9b1e3d5c7a2"
down_revision = "c8d4e91f2a10"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_action_track_record_plant_id", "action_track_record", ["plant_id"]),
    ("ix_agent_run_steps_case_id", "agent_run_steps", ["case_id"]),
    ("ix_agent_run_steps_plant_id", "agent_run_steps", ["plant_id"]),
    ("ix_autonomy_kill_switches_plant_id", "autonomy_kill_switches", ["plant_id"]),
    ("ix_compliance_rules_plant_id", "compliance_rules", ["plant_id"]),
    ("ix_energy_baseline_models_plant_id", "energy_baseline_models", ["plant_id"]),
    ("ix_equipment_condition_asset_id", "equipment_condition", ["asset_id"]),
    ("ix_equipment_condition_plant_id", "equipment_condition", ["plant_id"]),
    ("ix_knowledge_chunks_document_id", "knowledge_chunks", ["document_id"]),
    ("ix_knowledge_chunks_plant_id", "knowledge_chunks", ["plant_id"]),
    ("ix_line_state_transitions_line_id", "line_state_transitions", ["line_id"]),
    ("ix_line_state_transitions_observed_at_utc", "line_state_transitions", ["observed_at_utc"]),
    ("ix_line_state_transitions_plant_id", "line_state_transitions", ["plant_id"]),
    ("ix_manual_issue_reports_plant_id", "manual_issue_reports", ["plant_id"]),
    ("ix_manual_production_observations_case_id", "manual_production_observations", ["case_id"]),
    ("ix_manual_production_observations_line_id", "manual_production_observations", ["line_id"]),
    ("ix_manual_production_observations_plant_id", "manual_production_observations", ["plant_id"]),
    ("ix_proactive_briefs_plant_id", "proactive_briefs", ["plant_id"]),
    ("ix_shadow_decisions_case_id", "shadow_decisions", ["case_id"]),
    ("ix_shadow_decisions_plant_id", "shadow_decisions", ["plant_id"]),
)


def upgrade() -> None:
    for idx_name, table_name, cols in _INDEXES:
        op.create_index(idx_name, table_name, cols, if_not_exists=True)


def downgrade() -> None:
    for idx_name, table_name, _cols in reversed(_INDEXES):
        op.drop_index(idx_name, table_name=table_name, if_exists=True)
