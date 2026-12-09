from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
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


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    shift_id: Mapped[str] = mapped_column(ForeignKey("shifts.id"), nullable=False)
    ot_week_hours: Mapped[float] = mapped_column(Float, default=0.0)
    hours_since_last_shift: Mapped[float] = mapped_column(Float, default=12.0)
    weekly_off: Mapped[bool] = mapped_column(Boolean, default=False)
    on_leave: Mapped[bool] = mapped_column(Boolean, default=False)
    absent: Mapped[bool] = mapped_column(Boolean, default=False)
    assigned_case_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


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
    est_ot_cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    excluded_reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    selected_for_action: Mapped[bool] = mapped_column(Boolean, default=False)
    evaluated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EhsIncident(Base):
    """Human-reported EHS incident and CAPA record (no live CCTV monitoring claimed)."""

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
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    reported_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    cleared_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
