from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class AgentRunStep(Base):
    """Per-node execution step inside a checkpointed case graph run."""

    __tablename__ = "agent_run_steps"
    __table_args__ = (Index("ix_agent_run_steps_case_seq", "plant_id", "case_id", "step_seq"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_execution_runs.id", ondelete="SET NULL"), nullable=True)
    node_name: Mapped[str] = mapped_column(String(48), nullable=False)
    step_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="succeeded")
    tool_calls_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class KnowledgeChunk(Base):
    """Plant-partitioned text chunk and vector projection framed strictly as untrusted retrieval data."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_knowledge_chunk_doc_idx"),
        Index("ix_knowledge_chunks_plant_synth", "plant_id", "is_synthetic"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("plant_knowledge_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(JSONB, nullable=False, default=list)
    embedding_source: Mapped[str] = mapped_column(String(48), nullable=False, default="deterministic_hash_projection")
    untrusted_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ComplianceRule(Base):
    """Configurable compliance pack rule requiring authorized review and source_ref before activation."""

    __tablename__ = "compliance_rules"
    __table_args__ = (
        UniqueConstraint("plant_id", "rule_code", name="uq_compliance_rule_plant_code"),
        Index("ix_compliance_rules_pack_status", "plant_id", "pack", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    rule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    pack: Mapped[str] = mapped_column(String(24), nullable=False)  # india, eu, custom
    category: Mapped[str] = mapped_column(String(48), nullable=False)
    scope: Mapped[str] = mapped_column(String(64), nullable=False, default="plant")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    parameters: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(240), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")  # draft, reviewed, retired
    reviewed_by_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_by_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reviewed_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_from_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_to_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class EnergyBaselineModel(Base):
    """Fitted energy-vs-production regression baseline with fit statistics and validity flag."""

    __tablename__ = "energy_baseline_models"
    __table_args__ = (Index("ix_energy_baseline_plant_line", "plant_id", "line_id", "is_valid"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_type: Mapped[str] = mapped_column(String(48), nullable=False, default="linear_production_regression")
    drivers: Mapped[list[str]] = mapped_column(JSONB, default=list)
    coefficients: Mapped[dict[str, float]] = mapped_column(JSONB, default=dict)
    intercept: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    r_squared: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    rmse: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cv_rmse_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid_from_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class EquipmentConditionRecord(Base):
    """Asset-class statistical condition score and explicitly heuristic time-to-threshold estimate."""

    __tablename__ = "equipment_condition"
    __table_args__ = (Index("ix_equipment_condition_plant_asset", "plant_id", "asset_id", "updated_at_utc"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("utility_assets.id"), nullable=False, index=True)
    asset_class: Mapped[str] = mapped_column(String(32), nullable=False)
    health_index: Mapped[float] = mapped_column(Float, nullable=False)
    method: Mapped[str] = mapped_column(String(80), nullable=False)
    features: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    trend_slope: Mapped[float | None] = mapped_column(Float, nullable=True)
    heuristic_hours_to_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    uncertainty_low_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    uncertainty_high_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    calibrated_rul: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ShadowDecision(Base):
    """Shadow-mode autonomy log comparing proposed action against eventual human decision and outcome."""

    __tablename__ = "shadow_decisions"
    __table_args__ = (Index("ix_shadow_decisions_plant_kind", "plant_id", "action_kind", "created_at_utc"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    action_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    would_execute_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    human_decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    matched_human: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verification_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    safety_violation: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    resolved_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ActionTrackRecord(Base):
    """Rolling agent/action track record governing earned autonomy promotion eligibility and demotion."""

    __tablename__ = "action_track_record"
    __table_args__ = (
        UniqueConstraint("plant_id", "agent_name", "action_kind", name="uq_action_track_record"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    agent_name: Mapped[str] = mapped_column(String(64), nullable=False)
    action_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    proposals_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    approvals_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejections_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    executions_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    verified_successes_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    verified_failures_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    safety_violations_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_event_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AutonomyKillSwitch(Base):
    """Per-plant, per-domain, or per-action-kind kill switch halting automatic execution immediately."""

    __tablename__ = "autonomy_kill_switches"
    __table_args__ = (
        UniqueConstraint("plant_id", "scope_type", "scope_value", name="uq_autonomy_kill_switch"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    scope_type: Mapped[str] = mapped_column(String(24), nullable=False)  # plant, domain, action_kind
    scope_value: Mapped[str] = mapped_column(String(64), nullable=False)
    halted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    updated_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ProactiveBrief(Base):
    """Scheduled daily operational brief, weekly optimization plan, and compliance calendar snapshot."""

    __tablename__ = "proactive_briefs"
    __table_args__ = (
        UniqueConstraint("plant_id", "brief_type", "period_key", name="uq_proactive_brief_period"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    brief_type: Mapped[str] = mapped_column(String(32), nullable=False)  # daily_brief, weekly_plan, compliance_calendar
    period_key: Mapped[str] = mapped_column(String(32), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    summary_text: Mapped[str] = mapped_column(Text, nullable=False)
    summary_source: Mapped[str] = mapped_column(String(32), nullable=False, default="deterministic_fallback")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    generated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
