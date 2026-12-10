from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class AppUser(Base):
    __tablename__ = "app_users"

    id: Mapped[str] = mapped_column(String(24), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    employee_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class IdentityPlantEntitlement(Base):
    """Server-side OIDC identity (issuer + subject) to plant_id and role entitlement mapping."""

    __tablename__ = "identity_plant_entitlements"
    __table_args__ = (
        UniqueConstraint("issuer", "subject", "plant_id", name="uq_identity_plant_entitlement"),
        Index("ix_identity_entitlement_lookup", "issuer", "subject", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AppRolePermission(Base):
    __tablename__ = "app_role_permissions"
    __table_args__ = (UniqueConstraint("plant_id", "role", name="uq_app_role_perm_plant_role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    ui_group: Mapped[str] = mapped_column(String(32), nullable=False)
    approval_level: Mapped[int] = mapped_column(Integer, default=0)
    can_approve: Mapped[bool] = mapped_column(Boolean, default=True)
    can_execute_actions: Mapped[bool] = mapped_column(Boolean, default=True)
    can_edit_config: Mapped[bool] = mapped_column(Boolean, default=False)
    allowed_screens: Mapped[list[str]] = mapped_column(JSONB, default=list)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index(
            "uq_notifications_plant_case_subject",
            "plant_id",
            "case_id",
            "subject",
            unique=True,
            postgresql_where=text("case_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    target_roles: Mapped[list[str]] = mapped_column(JSONB, default=list)
    severity: Mapped[str] = mapped_column(String(24), default="info")
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(String(64), default="In-app (synthetic)")
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ShiftHandover(Base):
    __tablename__ = "shift_handovers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    handover_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    from_shift: Mapped[str] = mapped_column(String(16), nullable=False)
    to_shift: Mapped[str] = mapped_column(String(16), nullable=False)
    prepared_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    prepared_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    unresolved_cases: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    pending_mv_records: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    open_ehs_items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    readiness_score: Mapped[int] = mapped_column(Integer, default=100)
    readiness_notes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    draft_summary: Mapped[str] = mapped_column(Text, nullable=False)
    summary_source: Mapped[str] = mapped_column(String(32), default="deterministic_fallback")  # domo_ai or deterministic_fallback
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class CopilotSession(Base):
    __tablename__ = "copilot_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor_role: Mapped[str] = mapped_column(String(64), default="Shift Lead")
    title: Mapped[str] = mapped_column(String(200), default="Operations Advisory Session")
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CopilotMessage(Base):
    __tablename__ = "copilot_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("copilot_sessions.id"), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(24), nullable=False)  # user, assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), default="deterministic_fallback")
    citations: Mapped[list[str]] = mapped_column(JSONB, default=list)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SimulationRun(Base):
    __tablename__ = "simulation_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    scenario_key: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="running")  # idle, running, paused, completed
    sim_time_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    step_index: Mapped[int] = mapped_column(Integer, default=0)
    live_stream_active: Mapped[bool] = mapped_column(Boolean, default=False)
    tick_interval_s: Mapped[float] = mapped_column(Float, default=2.0)
    log_entries: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
