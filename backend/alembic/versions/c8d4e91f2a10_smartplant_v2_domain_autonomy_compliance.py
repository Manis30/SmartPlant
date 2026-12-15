"""Add SmartPlant v2 runtime step, knowledge chunk, compliance rule, baseline, condition, autonomy, and proactive brief tables."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.db.rls import force_tenant_rls

revision = "c8d4e91f2a10"
down_revision = "37ecf612a04b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "plant_action_policies",
        sa.Column("autonomy_mode", sa.String(length=24), nullable=False, server_default="supervised"),
    )
    op.add_column("case_impact_ledger", sa.Column("double_count_key", sa.String(length=120), nullable=True))
    op.add_column("case_impact_ledger", sa.Column("baseline_reference", sa.String(length=120), nullable=True))
    op.add_column("case_impact_ledger", sa.Column("confidence_basis", sa.Text(), nullable=True))
    op.create_index("ix_case_impact_double_count", "case_impact_ledger", ["plant_id", "double_count_key"])

    op.create_table(
        "agent_run_steps",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("case_id", sa.String(length=36), sa.ForeignKey("incident_cases.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.String(length=36), sa.ForeignKey("agent_execution_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("node_name", sa.String(length=48), nullable=False),
        sa.Column("step_seq", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("tool_calls_count", sa.Integer(), nullable=False),
        sa.Column("tokens_used", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Float(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("details", JSONB, nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("started_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_run_steps_case_seq", "agent_run_steps", ["plant_id", "case_id", "step_seq"])

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column(
            "document_id",
            sa.String(length=36),
            sa.ForeignKey("plant_knowledge_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("checksum", sa.String(length=64), nullable=False),
        sa.Column("embedding", JSONB, nullable=False),
        sa.Column("embedding_source", sa.String(length=48), nullable=False),
        sa.Column("untrusted_data", sa.Boolean(), nullable=False),
        sa.Column("metadata_json", JSONB, nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("document_id", "chunk_index", name="uq_knowledge_chunk_doc_idx"),
    )
    op.create_index("ix_knowledge_chunks_plant_synth", "knowledge_chunks", ["plant_id", "is_synthetic"])

    op.create_table(
        "compliance_rules",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("rule_code", sa.String(length=64), nullable=False),
        sa.Column("pack", sa.String(length=24), nullable=False),
        sa.Column("category", sa.String(length=48), nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("parameters", JSONB, nullable=True),
        sa.Column("source_ref", sa.String(length=240), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reviewed_by_role", sa.String(length=64), nullable=True),
        sa.Column("reviewed_by_name", sa.String(length=120), nullable=True),
        sa.Column("reviewed_by_issuer", sa.String(length=255), nullable=True),
        sa.Column("reviewed_by_subject", sa.String(length=255), nullable=True),
        sa.Column("reviewed_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_from_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_to_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plant_id", "rule_code", name="uq_compliance_rule_plant_code"),
    )
    op.create_index("ix_compliance_rules_pack_status", "compliance_rules", ["plant_id", "pack", "status"])

    op.create_table(
        "energy_baseline_models",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("asset_id", sa.String(length=32), nullable=True),
        sa.Column("line_id", sa.String(length=32), nullable=True),
        sa.Column("model_type", sa.String(length=48), nullable=False),
        sa.Column("drivers", JSONB, nullable=False),
        sa.Column("coefficients", JSONB, nullable=False),
        sa.Column("intercept", sa.Float(), nullable=False),
        sa.Column("r_squared", sa.Float(), nullable=False),
        sa.Column("rmse", sa.Float(), nullable=False),
        sa.Column("cv_rmse_pct", sa.Float(), nullable=True),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("is_valid", sa.Boolean(), nullable=False),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("valid_from_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_energy_baseline_plant_line", "energy_baseline_models", ["plant_id", "line_id", "is_valid"])

    op.create_table(
        "equipment_condition",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("asset_id", sa.String(length=32), sa.ForeignKey("utility_assets.id"), nullable=False),
        sa.Column("asset_class", sa.String(length=32), nullable=False),
        sa.Column("health_index", sa.Float(), nullable=False),
        sa.Column("method", sa.String(length=80), nullable=False),
        sa.Column("features", JSONB, nullable=False),
        sa.Column("trend_slope", sa.Float(), nullable=True),
        sa.Column("heuristic_hours_to_threshold", sa.Float(), nullable=True),
        sa.Column("uncertainty_low_hours", sa.Float(), nullable=True),
        sa.Column("uncertainty_high_hours", sa.Float(), nullable=True),
        sa.Column("calibrated_rul", sa.Boolean(), nullable=False),
        sa.Column("evidence_ids", JSONB, nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_equipment_condition_plant_asset", "equipment_condition", ["plant_id", "asset_id", "updated_at_utc"])

    op.create_table(
        "shadow_decisions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("case_id", sa.String(length=36), sa.ForeignKey("incident_cases.id", ondelete="CASCADE"), nullable=False),
        sa.Column("action_kind", sa.String(length=64), nullable=False),
        sa.Column("domain", sa.String(length=32), nullable=False),
        sa.Column("would_execute_payload", JSONB, nullable=False),
        sa.Column("human_decision", sa.String(length=32), nullable=True),
        sa.Column("matched_human", sa.Boolean(), nullable=True),
        sa.Column("verification_outcome", sa.String(length=32), nullable=True),
        sa.Column("safety_violation", sa.Boolean(), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at_utc", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_shadow_decisions_plant_kind", "shadow_decisions", ["plant_id", "action_kind", "created_at_utc"])

    op.create_table(
        "action_track_record",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("agent_name", sa.String(length=64), nullable=False),
        sa.Column("action_kind", sa.String(length=64), nullable=False),
        sa.Column("proposals_count", sa.Integer(), nullable=False),
        sa.Column("approvals_count", sa.Integer(), nullable=False),
        sa.Column("rejections_count", sa.Integer(), nullable=False),
        sa.Column("executions_count", sa.Integer(), nullable=False),
        sa.Column("verified_successes_count", sa.Integer(), nullable=False),
        sa.Column("verified_failures_count", sa.Integer(), nullable=False),
        sa.Column("safety_violations_count", sa.Integer(), nullable=False),
        sa.Column("last_event_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plant_id", "agent_name", "action_kind", name="uq_action_track_record"),
    )

    op.create_table(
        "autonomy_kill_switches",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("scope_type", sa.String(length=24), nullable=False),
        sa.Column("scope_value", sa.String(length=64), nullable=False),
        sa.Column("halted", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("updated_by_role", sa.String(length=64), nullable=False),
        sa.Column("updated_by_name", sa.String(length=120), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plant_id", "scope_type", "scope_value", name="uq_autonomy_kill_switch"),
    )

    op.create_table(
        "proactive_briefs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("plant_id", sa.String(length=32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("brief_type", sa.String(length=32), nullable=False),
        sa.Column("period_key", sa.String(length=32), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("summary_text", sa.Text(), nullable=False),
        sa.Column("summary_source", sa.String(length=32), nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("evidence_ids", JSONB, nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("generated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plant_id", "brief_type", "period_key", name="uq_proactive_brief_period"),
    )

    scope = "NULLIF(current_setting('smartplant.plant_id', true), '')"
    for table in (
        "agent_run_steps",
        "knowledge_chunks",
        "compliance_rules",
        "energy_baseline_models",
        "equipment_condition",
        "shadow_decisions",
        "action_track_record",
        "autonomy_kill_switches",
        "proactive_briefs",
    ):
        force_tenant_rls(op.get_bind(), table, f"{table}.plant_id = {scope}")


def downgrade() -> None:
    for table in (
        "proactive_briefs",
        "autonomy_kill_switches",
        "action_track_record",
        "shadow_decisions",
        "equipment_condition",
        "energy_baseline_models",
        "compliance_rules",
        "knowledge_chunks",
        "agent_run_steps",
    ):
        op.drop_table(table)
    op.drop_index("ix_case_impact_double_count", table_name="case_impact_ledger")
    op.drop_column("case_impact_ledger", "confidence_basis")
    op.drop_column("case_impact_ledger", "baseline_reference")
    op.drop_column("case_impact_ledger", "double_count_key")
    op.drop_column("plant_action_policies", "autonomy_mode")
