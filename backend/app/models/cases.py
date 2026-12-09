from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class IncidentCase(Base):
    __tablename__ = "incident_cases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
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
    owner_role: Mapped[str] = mapped_column(String(64), default="Maintenance Lead")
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

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    plan_version: Mapped[int] = mapped_column(Integer, default=1)
    level: Mapped[int] = mapped_column(Integer, default=0)
    action_scope: Mapped[str] = mapped_column(String(200), nullable=False)
    restricted_action_type: Mapped[str] = mapped_column(String(64), nullable=False)  # equipment_isolation, overtime, schedule_change, reassignment
    required_roles: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(32), default="Pending", index=True)  # Pending, Approved, Revision Requested, Rejected, Escalated
    decided_by_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_by_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkAction(Base):
    __tablename__ = "work_actions"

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
    owner_role: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_name: Mapped[str] = mapped_column(String(120), nullable=False)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=True)
    restricted_action_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="Pending Approval", index=True)
    notes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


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
    est_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    est_inr: Mapped[float] = mapped_column(Float, default=0.0)
    baseline_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    post_action_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    post_action_units: Mapped[float | None] = mapped_column(Float, nullable=True)
    measured_savings_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    measured_savings_inr: Mapped[float | None] = mapped_column(Float, nullable=True)
    window_start_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    window_end_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    quality_passed: Mapped[bool] = mapped_column(Boolean, default=False)
    boundary_supported: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(32), default="Pending", index=True)  # Pending, Verified, Rejected
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    methodology: Mapped[str] = mapped_column(
        Text,
        default="Production-normalized baseline SEC x post-action units minus comparable post-action metered kWh",
    )
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    evaluated_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
