from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class Shift(Base):
    __tablename__ = "shifts"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(48), nullable=False)
    start_hour: Mapped[int] = mapped_column(Integer, nullable=False)
    end_hour: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(32), nullable=False)


class Vendor(Base):
    __tablename__ = "vendors"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    vendor_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    specialty: Mapped[str] = mapped_column(String(80), nullable=False)
    contract_headcount_cap: Mapped[int] = mapped_column(Integer, default=20)
    capacity_observed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hourly_rate: Mapped[float] = mapped_column(Float, default=420.0)
    sla_response_hours: Mapped[float] = mapped_column(Float, default=4.0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class Employee(Base):
    __tablename__ = "employees"
    __table_args__ = (CheckConstraint(
        "(recovery_assignable_minutes IS NULL AND recovery_capacity_as_of_utc IS NULL) OR "
        "(recovery_assignable_minutes IS NOT NULL AND recovery_assignable_minutes BETWEEN 0 AND 1440 "
        "AND recovery_capacity_as_of_utc IS NOT NULL)",
        name="ck_employee_recovery_capacity_observation",
    ),)

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    shift_id: Mapped[str] = mapped_column(ForeignKey("shifts.id"), nullable=False)
    employment_type: Mapped[str] = mapped_column(String(24), default="direct", index=True)  # direct | contractor
    vendor_id: Mapped[str | None] = mapped_column(ForeignKey("vendors.id"), nullable=True, index=True)
    hire_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    gender: Mapped[str | None] = mapped_column(String(16), nullable=True)  # aggregate reporting only; never used in decisions
    ot_week_hours: Mapped[float] = mapped_column(Float, default=0.0)
    hours_since_last_shift: Mapped[float] = mapped_column(Float, default=12.0)
    last_shift_end_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rest_hours_as_of_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ot_week_as_of_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovery_assignable_minutes: Mapped[int | None] = mapped_column(Integer)
    recovery_capacity_as_of_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    weekly_off: Mapped[bool] = mapped_column(Boolean, default=False)
    on_leave: Mapped[bool] = mapped_column(Boolean, default=False)
    absent: Mapped[bool] = mapped_column(Boolean, default=False)
    assigned_case_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class WorkforceAbsenceRecord(Base):
    __tablename__ = "workforce_absences"
    __table_args__ = (
        Index("uq_wf_absence_plant_idem", "plant_id", "idempotency_key", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    vendor_id: Mapped[str | None] = mapped_column(ForeignKey("vendors.id"), nullable=True, index=True)
    shift_id: Mapped[str] = mapped_column(ForeignKey("shifts.id"), nullable=False, index=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    employment_type: Mapped[str] = mapped_column(String(24), default="direct")
    absence_date_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(48), nullable=False)  # sick_leave, annual_leave, emergency_leave, no_show
    planned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    source_system: Mapped[str] = mapped_column(String(48), default="synthetic_seed")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkforceAttritionRecord(Base):
    __tablename__ = "workforce_attritions"
    __table_args__ = (
        Index("uq_wf_attrition_plant_idem", "plant_id", "idempotency_key", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    employee_id: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    employee_name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    shift_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    employment_type: Mapped[str] = mapped_column(String(24), default="direct")
    vendor_id: Mapped[str | None] = mapped_column(ForeignKey("vendors.id"), nullable=True, index=True)
    vendor_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    separation_date_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(48), nullable=False)  # voluntary_resignation, involuntary_termination, contract_end, retirement
    voluntary: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_system: Mapped[str] = mapped_column(String(48), default="synthetic_seed")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PayrollSettlement(Base):
    """Source-authenticated, aggregate payroll settlement for a completed workforce action."""

    __tablename__ = "payroll_settlements"
    __table_args__ = (
        UniqueConstraint("plant_id", "settlement_id", name="uq_payroll_settlement_plant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    action_code: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    settlement_id: Mapped[str] = mapped_column(String(128), nullable=False)
    settled_hours: Mapped[float] = mapped_column(Float, nullable=False)
    settled_cost: Mapped[float] = mapped_column(Float, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(8), nullable=False)
    source_reference: Mapped[str] = mapped_column(String(160), nullable=False)
    settled_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    service_account_id: Mapped[str] = mapped_column(ForeignKey("integration_service_accounts.id"), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class EmployeeSkill(Base):
    __tablename__ = "employee_skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    skill_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    level: Mapped[int] = mapped_column(Integer, default=1)


class Certification(Base):
    __tablename__ = "certifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    cert_name: Mapped[str] = mapped_column(String(120), nullable=False)
    skill_name: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_on: Mapped[str] = mapped_column(String(20), nullable=False)
    expired: Mapped[bool] = mapped_column(Boolean, default=False)
    skill_code: Mapped[str | None] = mapped_column(String(64))
    expires_on_date: Mapped[date | None] = mapped_column(Date)


class SkillDefinition(Base):
    __tablename__ = "skill_definitions"
    __table_args__ = (UniqueConstraint("plant_id", "code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    requires_certification: Mapped[bool] = mapped_column(Boolean, nullable=False)


class AssetSkillRequirement(Base):
    __tablename__ = "asset_skill_requirements"
    __table_args__ = (UniqueConstraint("plant_id", "asset_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    asset_id: Mapped[str] = mapped_column(ForeignKey("utility_assets.id"), nullable=False)
    skill_definition_id: Mapped[int] = mapped_column(ForeignKey("skill_definitions.id"), nullable=False)
    requires_loto: Mapped[bool] = mapped_column(Boolean, nullable=False)


class WorkforceCandidateEval(Base):
    __tablename__ = "workforce_candidate_evals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    request_type: Mapped[str] = mapped_column(String(48), nullable=False)
    required_skill: Mapped[str] = mapped_column(String(64), nullable=False)
    target_shift: Mapped[str] = mapped_column(String(16), nullable=False)
    target_line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False)
    employee_name: Mapped[str] = mapped_column(String(120), nullable=False)
    employee_role: Mapped[str] = mapped_column(String(64), nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    rank_score: Mapped[float] = mapped_column(Float, default=0.0)
    est_ot_cost: Mapped[float] = mapped_column(Float, default=0.0)
    reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    excluded_reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    selected_for_action: Mapped[bool] = mapped_column(Boolean, default=False)
    evaluated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EhsIncident(Base):
    """Human- or panel-reported EHS incident and CAPA record (no live CCTV monitoring claimed)."""

    __tablename__ = "ehs_incidents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    ehs_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    reported_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    reported_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), nullable=False)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    incident_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(32), default="Medium")
    description: Mapped[str] = mapped_column(Text, nullable=False)
    emergency_procedure_ref: Mapped[str] = mapped_column(
        String(160),
        default="Site Certified Emergency & Fire Procedure SOP-EHS-01 (authoritative)",
    )
    hazard_cleared: Mapped[bool] = mapped_column(Boolean, default=False)
    capa_status: Mapped[str] = mapped_column(String(32), default="Open")
    capa_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    clearance_capa_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    reinspection_evidence_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    permit_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    cleared_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cleared_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    reported_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    cleared_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class PermitToWorkStatus(Base):
    """Read-only mirror of a site permit system; never represents AI safety clearance."""

    __tablename__ = "permit_to_work_statuses"
    __table_args__ = (
        UniqueConstraint("plant_id", "permit_id", name="uq_ptw_plant_permit"),
        Index("ix_ptw_plant_case_status", "plant_id", "case_id", "status"),
        CheckConstraint(
            "(loto_state IS NULL AND loto_observed_at_utc IS NULL) OR "
            "(loto_state IS NOT NULL AND loto_state IN ('verified_applied','released','unknown') "
            "AND loto_observed_at_utc IS NOT NULL)",
            name="ck_permit_loto_observation",
        ),
        Index(
            "ix_ptw_plant_active_expiry", "plant_id", "expires_at_utc",
            postgresql_where=text("status = 'active' AND expires_at_utc IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    permit_id: Mapped[str] = mapped_column(String(96), nullable=False)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    zone_id: Mapped[str | None] = mapped_column(ForeignKey("zones.id"), nullable=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    permit_type: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_id: Mapped[str | None] = mapped_column(String(32))
    loto_state: Mapped[str | None] = mapped_column(String(24))
    loto_observed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), nullable=False)  # active, suspended, closed, cancelled
    source_reference: Mapped[str] = mapped_column(String(160), nullable=False)
    source_updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    service_account_id: Mapped[str] = mapped_column(ForeignKey("integration_service_accounts.id"), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    received_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class EhsPanelHeartbeat(Base):
    """Latest read-only connectivity pulse; never represents an all-clear or hazard clearance."""

    __tablename__ = "ehs_panel_heartbeats"
    __table_args__ = (
        UniqueConstraint("plant_id", "panel_id", name="uq_ehs_panel_heartbeat_plant_panel"),
        Index("ix_ehs_panel_heartbeat_plant_last_seen", "plant_id", "last_seen_at_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    panel_id: Mapped[str] = mapped_column(String(64), nullable=False)
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), nullable=False)
    reported_state: Mapped[str] = mapped_column(String(24), nullable=False)  # connected, communication_fault
    source_id: Mapped[str] = mapped_column(String(120), nullable=False)
    source_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    source_ts_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    connectivity_alerted_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
