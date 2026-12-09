from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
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


class SourceEvent(Base):
    __tablename__ = "source_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    source_domain: Mapped[str] = mapped_column(String(32), nullable=False)  # utilities, energy, workforce, ehs, production
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    zone_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    employee_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    root_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    parent_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    hop_count: Mapped[int] = mapped_column(Integer, default=0)
    occurred_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    quality_status: Mapped[str] = mapped_column(String(32), default="good")
    dedupe_status: Mapped[str] = mapped_column(String(32), default="accepted")  # accepted, suppressed_duplicate, blocked_loop
    dedupe_of_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    case_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    config_version: Mapped[int] = mapped_column(Integer, default=1)
