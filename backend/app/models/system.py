from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class LlmBudgetWindow(Base):
    __tablename__ = "llm_budget_windows"
    __table_args__ = (CheckConstraint("reserved_tokens >= 0", name="ck_llm_budget_reserved_nonnegative"),)

    plant_id: Mapped[str] = mapped_column(String(32), ForeignKey("plants.id", ondelete="CASCADE"), primary_key=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(36), primary_key=True)
    window_day_utc: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)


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
    employee_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), nullable=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class IntegrationServiceAccount(Base):
    """Plant-bound, single-domain machine identity; only the token digest is persisted."""

    __tablename__ = "integration_service_accounts"
    __table_args__ = (
        UniqueConstraint("token_prefix", name="uq_integration_service_account_prefix"),
        Index("ix_integration_service_account_plant_scope", "plant_id", "source_domain", "is_active"),
        Index("ix_integration_service_accounts_rotated_from", "rotated_from_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    source_domain: Mapped[str] = mapped_column(String(24), nullable=False)
    token_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False, index=True)
    created_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    revoked_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_from_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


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


class PlantNotificationRoute(Base):
    """Per-plant Teams delivery route; the webhook secret stays in worker environment."""

    __tablename__ = "plant_notification_routes"

    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(String(24), default="teams", nullable=False)
    webhook_env_var: Mapped[str] = mapped_column(String(96), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class NotificationDelivery(Base):
    """At-most-once external delivery attempt, separate from in-app notification and human acknowledgement."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (UniqueConstraint("notification_id", name="uq_notification_delivery_notification"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    notification_id: Mapped[str] = mapped_column(ForeignKey("notifications.id"), nullable=False, index=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="queued", nullable=False, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    attempted_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PlantCmmsRoute(Base):
    """Opt-in plant-specific generic CMMS REST endpoint; credentials stay in worker environment."""

    __tablename__ = "plant_cmms_routes"

    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), primary_key=True)
    endpoint_url: Mapped[str] = mapped_column(String(512), nullable=False)
    bearer_token_env_var: Mapped[str] = mapped_column(String(96), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    updated_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ScheduledJob(Base):
    """Durable due-time work for follow-through and verification, claimed by workers with leases."""

    __tablename__ = "scheduled_jobs"
    __table_args__ = (
        UniqueConstraint("plant_id", "dedupe_key", name="uq_scheduled_job_plant_dedupe"),
        Index("ix_scheduled_jobs_due", "status", "run_at_utc", "locked_until_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    work_action_id: Mapped[str | None] = mapped_column(ForeignKey("work_actions.id"), nullable=True, index=True)
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="queued", nullable=False, index=True)
    run_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    locked_until_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    completed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("uq_audit_events_event_hash", "event_hash", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_name: Mapped[str] = mapped_column(String(120), nullable=False)
    actor_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actor_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kind: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    previous_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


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
    acknowledged_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    acknowledged_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)


class CopilotSession(Base):
    __tablename__ = "copilot_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor_role: Mapped[str] = mapped_column(String(64), default="Production Line Supervisor")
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


class PlantKnowledgeDocument(Base):
    """Versioned plant-controlled SOP/reference text for evidence-cited agent retrieval."""

    __tablename__ = "plant_knowledge_documents"
    __table_args__ = (
        UniqueConstraint("plant_id", "document_code", "version", name="uq_plant_knowledge_document_version"),
        Index("ix_plant_knowledge_active_domain", "plant_id", "domain", "is_active"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    document_code: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    domain: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_reference: Mapped[str] = mapped_column(String(240), nullable=False)
    effective_from_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    effective_to_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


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
