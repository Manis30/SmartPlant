from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, false, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class TelemetryReading(Base):
    __tablename__ = "telemetry_readings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    sensor_id: Mapped[str] = mapped_column(ForeignKey("tag_mappings.id"), nullable=False, index=True)
    asset_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    ts_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    quality_flag: Mapped[str] = mapped_column(String(32), default="good", index=True)  # good, stale, missing, out_of_range, comms_loss
    source_system: Mapped[str] = mapped_column(String(64), default="synthetic_simulator")
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class DataQualityEvent(Base):
    __tablename__ = "data_quality_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    sensor_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    asset_id: Mapped[str] = mapped_column(String(32), nullable=False)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quality_flag: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=False)
    blocks_recovery_claim: Mapped[bool] = mapped_column(Boolean, default=True)
    detected_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Alarm(Base):
    __tablename__ = "alarms"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    sensor_id: Mapped[str] = mapped_column(ForeignKey("tag_mappings.id"), nullable=False, index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("utility_assets.id"), nullable=False, index=True)
    rule_code: Mapped[str] = mapped_column(String(16), nullable=False)
    rule_name: Mapped[str] = mapped_column(String(120), nullable=False)
    severity: Mapped[str] = mapped_column(String(32), nullable=False)
    is_critical: Mapped[bool] = mapped_column(Boolean, default=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    threshold_expr: Mapped[str] = mapped_column(String(120), nullable=False)
    state: Mapped[str] = mapped_column(String(32), default="Active", index=True)  # Active, Cleared, Suppressed
    probable_cause: Mapped[str] = mapped_column(Text, default="")
    raised_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    cleared_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ack_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ack_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ack_due_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ack_breached: Mapped[bool] = mapped_column(Boolean, default=False)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)


class LineStateTransition(Base):
    """Immutable MES observations used for attributable production measurements."""

    __tablename__ = "line_state_transitions"
    __table_args__ = (
        Index("ix_line_state_transitions_line_time", "plant_id", "line_id", "observed_at_utc"),
        Index("uq_line_state_transitions_source", "plant_id", "source_event_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    line_id: Mapped[str] = mapped_column(ForeignKey("production_lines.id"), nullable=False, index=True)
    source_event_id: Mapped[str] = mapped_column(ForeignKey("source_events.id"), nullable=False)
    observed_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    units_per_hour_actual: Mapped[float | None] = mapped_column(Float, nullable=True)
    good_units_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    scrap_units_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    planned_stop: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    stop_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quality_status: Mapped[str] = mapped_column(String(32), nullable=False, default="good")
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class ManualProductionObservation(Base):
    __tablename__ = "manual_production_observations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("incident_cases.id"), nullable=False, index=True)
    line_id: Mapped[str] = mapped_column(ForeignKey("production_lines.id"), nullable=False, index=True)
    observed_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    good_units_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    scrap_units_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    recorded_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recorded_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    confirmed_by_issuer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    confirmed_by_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    confirmation_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class SourceEvent(Base):
    __tablename__ = "source_events"
    __table_args__ = (
        Index("ix_source_events_stream_sequence", "plant_id", "source_domain", "source_id", "source_sequence"),
        Index("uq_source_events_claimed_key", "plant_id", "source_domain", "idempotency_key",
              unique=True, postgresql_where=text("claims_idempotency_key")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    source_domain: Mapped[str] = mapped_column(String(32), nullable=False)  # utilities, energy, workforce, ehs, production
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    zone_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    employee_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_id: Mapped[str] = mapped_column(String(120), nullable=False, default="unknown")
    source_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    schema_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    claims_idempotency_key: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    received_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    root_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    parent_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    hop_count: Mapped[int] = mapped_column(Integer, default=0)
    occurred_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    quality_status: Mapped[str] = mapped_column(String(32), default="good")
    dedupe_status: Mapped[str] = mapped_column(String(32), default="accepted")  # accepted, duplicate, sequence_conflict, stale_sequence, blocked_loop
    dedupe_of_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class EventIngestJob(Base):
    """Durable PostgreSQL-backed event ingestion queue for bounded retries, lease recovery, and dead-letter visibility."""

    __tablename__ = "event_ingest_jobs"
    __table_args__ = (
        Index(
            "uq_ingest_jobs_plant_domain_key",
            "plant_id",
            "source_domain",
            "idempotency_key",
            unique=True,
        ),
        Index("ix_ingest_jobs_due", "status", "available_at_utc"),
        Index("ix_ingest_jobs_lease", "status", "locked_until_utc"),
        Index("ix_ingest_jobs_dead_letter_alert_due", "plant_id", "status", "dead_letter_alerted_at_utc", "received_at_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    source_domain: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    actor_role: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_name: Mapped[str] = mapped_column(String(120), nullable=False)
    actor_issuer: Mapped[str | None] = mapped_column(String(255))
    actor_subject: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)  # queued, processing, retrying, succeeded, failed_terminal, conflict_rejected
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    available_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    locked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locked_until_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("incident_cases.id"), nullable=True, index=True)
    agent_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    received_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dead_letter_alerted_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class WorkerHeartbeat(Base):
    """Sanitized PostgreSQL liveness signal for in-process or standalone EventIngestJob workers."""

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    process_role: Mapped[str] = mapped_column(String(24), nullable=False)  # worker, in_process
    status: Mapped[str] = mapped_column(String(24), default="running", index=True)  # running, draining, stopped, error
    concurrency: Mapped[int] = mapped_column(Integer, default=1)
    poll_interval_seconds: Mapped[float] = mapped_column(Float, default=1.0)
    lease_seconds: Mapped[int] = mapped_column(Integer, default=60)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    jobs_processed: Mapped[int] = mapped_column(Integer, default=0)
    jobs_failed: Mapped[int] = mapped_column(Integer, default=0)
    last_error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_heartbeat_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    stopped_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LiveStreamOutbox(Base):
    """Durable plant-scoped SSE outbox providing monotonic Last-Event-ID cursors and replay."""

    __tablename__ = "live_stream_outbox"
    __table_args__ = (
        Index("ix_live_outbox_plant_id_seq", "plant_id", "id"),
        Index("ix_live_outbox_plant_created_id", "plant_id", "created_at_utc", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    source_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    audit_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ingest_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class LiveStreamWatermark(Base):
    """Per-plant retained cursor watermark updated atomically during LiveStreamOutbox pruning."""

    __tablename__ = "live_stream_watermarks"

    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), primary_key=True)
    pruned_through_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    pruned_total: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_pruned_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
