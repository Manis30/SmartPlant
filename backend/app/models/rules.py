from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class RuleThreshold(Base):
    __tablename__ = "rule_thresholds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(48), nullable=False)  # sla, rule, energy, workforce, ranking
    value_num: Mapped[float | None] = mapped_column(Float, nullable=True)
    value_text: Mapped[str | None] = mapped_column(String(120), nullable=True)
    unit: Mapped[str] = mapped_column(String(32), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), default="seed")
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TariffSchedule(Base):
    __tablename__ = "tariff_schedules"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    from_hour: Mapped[int] = mapped_column(Integer, nullable=False)
    to_hour: Mapped[int] = mapped_column(Integer, nullable=False)
    rate_per_kwh: Mapped[float] = mapped_column(Float, nullable=False)


class LineBaselineSec(Base):
    __tablename__ = "line_baseline_sec"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    line_id: Mapped[str] = mapped_column(ForeignKey("production_lines.id"), nullable=False, index=True)
    baseline_sec: Mapped[float] = mapped_column(Float, nullable=False)
    target_sec: Mapped[float] = mapped_column(Float, nullable=False)
    history_30d: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    agreement_status: Mapped[str] = mapped_column(String(24), default="unreviewed", nullable=False)
    baseline_source: Mapped[str] = mapped_column(String(120), default="unverified", nullable=False)
    evidence_reference: Mapped[str | None] = mapped_column(String(512), nullable=True)
    customer_agreed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    customer_agreed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_from_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MaintenanceHistorySeed(Base):
    __tablename__ = "maintenance_history_seed"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    asset_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    days_ago: Mapped[int] = mapped_column(Integer, nullable=False)
    fault_type: Mapped[str] = mapped_column(String(200), nullable=False)
    downtime_min: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(32), default="Closed")


class SafetyHistorySeed(Base):
    __tablename__ = "safety_history_seed"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False)
    zone_id: Mapped[str] = mapped_column(String(32), nullable=False)
    days_ago: Mapped[int] = mapped_column(Integer, nullable=False)
    incident_type: Mapped[str] = mapped_column(String(200), nullable=False)
    severity: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="Closed")
    capa_note: Mapped[str] = mapped_column(String(120), default="CAPA closed")
