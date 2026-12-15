from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class IncidentCase(Base):
    __tablename__ = "incident_cases"
    __table_args__ = (
        UniqueConstraint("plant_id", "id", name="uq_incident_cases_plant_id_id"),
        ForeignKeyConstraint(
            ["plant_id", "repeat_of_case_id"], ["incident_cases.plant_id", "incident_cases.id"],
            name="fk_incident_cases_repeat_same_plant",
        ),
        Index("ix_incident_cases_plant_last_event", "plant_id", "last_event_at_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    last_event_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    repeat_of_case_id: Mapped[str | None] = mapped_column(String(36))
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    cause: Mapped[str] = mapped_column(Text, default="Under deterministic investigation")
    primary_domain: Mapped[str] = mapped_column(String(32), nullable=False)
    domains_involved: Mapped[list[str]] = mapped_column(JSONB, default=list)
    affected_zones: Mapped[list[str]] = mapped_column(JSONB, default=list)
    affected_lines: Mapped[list[str]] = mapped_column(JSONB, default=list)
    affected_assets: Mapped[list[str]] = mapped_column(JSONB, default=list)
    severity: Mapped[str] = mapped_column(String(32), default="Medium")
    status: Mapped[str] = mapped_column(String(48), default="Case Opened", index=True)

    # Priority ranking & business impact
    priority_score: Mapped[float] = mapped_column(Float, default=50.0)
    priority_rank_label: Mapped[str] = mapped_column(String(24), default="P2 - High")
    priority_breakdown: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    confidence: Mapped[float] = mapped_column(Float, default=0.9)
    business_impact: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

    # Ownership & SLA
    owner_role: Mapped[str] = mapped_column(String(64), default="Production Line Supervisor")
    owner_name: Mapped[str] = mapped_column(String(120), default="Unassigned")
    ack_status: Mapped[str] = mapped_column(String(32), default="Pending")  # Pending, Acknowledged, Breached
    ack_due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ack_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Approval & verification state
    approval_level: Mapped[int] = mapped_column(Integer, default=0)
    revision_count: Mapped[int] = mapped_column(Integer, default=0)
    verification_attempts: Mapped[int] = mapped_column(Integer, default=0)
    verification_failures: Mapped[int] = mapped_column(Integer, default=0)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    plant_head_hold: Mapped[bool] = mapped_column(Boolean, default=False)

    # Split recovery signals (equipment vs production)
    equipment_recovered: Mapped[bool] = mapped_column(Boolean, default=False)
    production_recovered: Mapped[bool] = mapped_column(Boolean, default=False)
    next_investigation: Mapped[str | None] = mapped_column(Text, nullable=True)

    is_emergency: Mapped[bool] = mapped_column(Boolean, default=False)
    scenario_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    opened_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    closed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    recommendations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    options_compared: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    llm_narrative: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)  # Separate from authoritative rule results
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class CaseEvent(Base):
    """Append-only lifecycle log for an incident case."""

    __tablename__ = "case_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_kind: Mapped[str] = mapped_column(String(48), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_name: Mapped[str] = mapped_column(String(120), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class AgentFinding(Base):
    __tablename__ = "agent_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    finding_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(String(32), default="Medium")
    confidence: Mapped[float] = mapped_column(Float, default=0.9)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_deterministic: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApprovalRecord(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        Index(
            "uq_approvals_active_scope",
            "case_id",
            "plan_version",
            "level",
            "restricted_action_type",
            "action_scope",
            unique=True,
            postgresql_where=text("status IN ('Pending', 'Approved')"),
        ),
        Index("ix_approvals_action_status", "action_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    action_id: Mapped[str | None] = mapped_column(ForeignKey("work_actions.id"), nullable=True, index=True)
    plan_snapshot_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    policy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_version: Mapped[int] = mapped_column(Integer, default=1)
    level: Mapped[int] = mapped_column(Integer, default=0)
    action_scope: Mapped[str] = mapped_column(String(200), nullable=False)
    restricted_action_type: Mapped[str] = mapped_column(String(64), nullable=False)  # equipment_isolation, overtime, schedule_change, reassignment
    required_roles: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(32), default="Pending", index=True)  # Pending, Approved, Revision Requested, Rejected, Escalated
    decided_by_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_by_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decided_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkAction(Base):
    __tablename__ = "work_actions"
    __table_args__ = (
        Index(
            "uq_work_actions_open_scope",
            "case_id",
            "action_kind",
            "recommendation_id",
            "asset_id",
            "line_id",
            "employee_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text("status NOT IN ('Superseded', 'Failed')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    action_kind: Mapped[str] = mapped_column(String(48), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    employee_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    required_skill_code: Mapped[str | None] = mapped_column(String(64))
    requires_loto: Mapped[bool | None] = mapped_column(Boolean)
    owner_role: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_name: Mapped[str] = mapped_column(String(120), nullable=False)
    requested_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requested_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_executor_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_executor_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=True)
    restricted_action_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recommendation_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    expected_benefit: Mapped[str | None] = mapped_column(Text, nullable=True)
    risks_constraints: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.9)
    auto_executed: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(32), default="Pending Approval", index=True)
    notes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    depends_on_action_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_by_issuer: Mapped[str | None] = mapped_column(String(255))
    started_by_subject: Mapped[str | None] = mapped_column(String(255))
    completed_by_issuer: Mapped[str | None] = mapped_column(String(255))
    completed_by_subject: Mapped[str | None] = mapped_column(String(255))
    due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ActionCommitment(Base):
    __tablename__ = "action_commitments"
    __table_args__ = (
        Index("uq_action_commitments_action", "work_action_id", unique=True),
        Index("ix_action_commitments_due", "status", "due_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    work_action_id: Mapped[str] = mapped_column(ForeignKey("work_actions.id"), nullable=False)
    owner_role: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_name: Mapped[str] = mapped_column(String(120), nullable=False)
    requested_due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="Requested", index=True)
    last_chased_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    chase_count: Mapped[int] = mapped_column(Integer, default=0)
    completion_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CmmsWorkRequestDraft(Base):
    __tablename__ = "cmms_work_request_drafts"
    __table_args__ = (Index("uq_cmms_work_request_draft_action", "work_action_id", unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    work_action_id: Mapped[str] = mapped_column(ForeignKey("work_actions.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="prepared", nullable=False, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    prepared_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    prepared_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    submitted_by_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submitted_by_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    submission_requested_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempted_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class VerificationRecord(Base):
    __tablename__ = "verifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    check_category: Mapped[str] = mapped_column(String(48), nullable=False)  # equipment_recovery, production_recovery, workforce_coverage, ehs_clearance
    status: Mapped[str] = mapped_column(String(32), default="Pending")  # Pending, Passed, Failed, Blocked_Stale_Data
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    explanation: Mapped[str] = mapped_column(Text, default="")
    verified_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvidenceRef(Base):
    __tablename__ = "evidence_references"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    evidence_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    evidence_type: Mapped[str] = mapped_column(String(32), nullable=False)  # SENSOR, METER, ORDER, ROSTER, EHS_REPORT, M&V, WORK_LOG
    source: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quality_flag: Mapped[str] = mapped_column(String(32), default="good")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    captured_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class EnergyBaselineMv(Base):
    __tablename__ = "energy_baselines_mv"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    mv_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    measure_type: Mapped[str] = mapped_column(String(48), nullable=False)  # standby_cut, air_leak_repair, tou_shift, pf_correction
    meter_boundary_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    est_kwh: Mapped[float | None] = mapped_column(Float)
    est_cost: Mapped[float | None] = mapped_column(Float)
    baseline_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    post_action_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    post_action_units: Mapped[float | None] = mapped_column(Float, nullable=True)
    measured_savings_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    measured_savings: Mapped[float | None] = mapped_column(Float, nullable=True)
    window_start_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    window_end_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    quality_passed: Mapped[bool] = mapped_column(Boolean, default=False)
    boundary_supported: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(32), default="Pending", index=True)  # Pending, Verified, Measured_NoSavings, Rejected
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    methodology: Mapped[str] = mapped_column(
        Text,
        default="Production-normalized baseline SEC x post-action units minus comparable post-action metered kWh",
    )
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    evaluated_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EnergyMvWindowEvidence(Base):
    """Meter and MES evidence for one same-condition pre/post M&V window."""

    __tablename__ = "energy_mv_window_evidence"
    __table_args__ = (
        UniqueConstraint("mv_id", "window_type", name="uq_energy_mv_window_type"),
        Index("ix_energy_mv_window_plant_case", "plant_id", "case_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    mv_id: Mapped[str] = mapped_column(ForeignKey("energy_baselines_mv.id"), nullable=False, index=True)
    line_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    window_type: Mapped[str] = mapped_column(String(16), nullable=False)  # baseline, post_action
    window_start_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    meter_boundary_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    meter_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    meter_quality_flag: Mapped[str | None] = mapped_column(String(24), nullable=True)
    meter_source_reference: Mapped[str | None] = mapped_column(String(160), nullable=True)
    meter_service_account_id: Mapped[str | None] = mapped_column(ForeignKey("integration_service_accounts.id"), nullable=True)
    production_units: Mapped[float | None] = mapped_column(Float, nullable=True)
    production_quality_flag: Mapped[str | None] = mapped_column(String(24), nullable=True)
    product_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shift_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    production_rate_band: Mapped[str | None] = mapped_column(String(32), nullable=True)
    production_source_reference: Mapped[str | None] = mapped_column(String(160), nullable=True)
    production_service_account_id: Mapped[str | None] = mapped_column(ForeignKey("integration_service_accounts.id"), nullable=True)
    received_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class CaseImpactEntry(Base):
    """Idempotent per-case operational impact ledger separating estimated, measured, verified, and unavailable measures."""

    __tablename__ = "case_impact_ledger"
    __table_args__ = (
        Index("uq_case_impact_plant_case_measure", "plant_id", "case_id", "measure_key", unique=True),
        Index("ix_case_impact_double_count", "plant_id", "double_count_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    measure_key: Mapped[str] = mapped_column(String(64), nullable=False)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    value_stage: Mapped[str] = mapped_column(String(24), nullable=False, index=True)  # estimated, measured, verified, unavailable
    status: Mapped[str] = mapped_column(String(32), nullable=False)  # estimated, measured, verified, pending, rejected, unavailable
    value_num: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    financial_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    cost_basis: Mapped[str | None] = mapped_column(Text, nullable=True)
    calculation_method: Mapped[str] = mapped_column(Text, nullable=False)
    window_start_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    window_end_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_timestamps: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    source_record_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    unavailable_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    double_count_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    baseline_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    confidence_basis: Mapped[str | None] = mapped_column(Text, nullable=True)
    recalculated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class AgentExecutionRun(Base):
    """Durable plant-scoped observability trace for deterministic agent & bounded model runs."""

    __tablename__ = "agent_execution_runs"
    __table_args__ = (
        Index("ix_agent_runs_plant_started", "plant_id", "started_at_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    agent_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    parent_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    source_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    trigger_kind: Mapped[str] = mapped_column(String(48), nullable=False)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ended_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)  # succeeded, partial, failed
    decision_mode: Mapped[str] = mapped_column(String(48), default="deterministic")
    model_used: Mapped[bool] = mapped_column(Boolean, default=False)
    model_provider: Mapped[str | None] = mapped_column(String(48), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    recommendation_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    permitted_tools_used: Mapped[list[str]] = mapped_column(JSONB, default=list)
    failure_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    retry_or_fallback_outcome: Mapped[str | None] = mapped_column(String(96), nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    investigation_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)

class RecoveryVerificationWindow(Base):
    __tablename__ = "recovery_verification_windows"
    __table_args__ = (
        Index("uq_recovery_window_active", "case_id", unique=True, postgresql_where=text("status = 'observing'")),
        Index("ix_recovery_windows_case_start", "case_id", "started_at_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    target_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_checked_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_gap_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)


class ManualIssueReport(Base):
    __tablename__ = "manual_issue_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    location: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reported_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reported_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="reported")
    reported_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
