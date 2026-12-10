from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class Plant(Base):
    __tablename__ = "plants"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    short_name: Mapped[str] = mapped_column(String(64), nullable=False)
    manufacturing_type: Mapped[str] = mapped_column(String(120), default="Precision Discrete Manufacturing")
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    currency_code: Mapped[str] = mapped_column(String(8), default="INR")
    currency_symbol: Mapped[str] = mapped_column(String(8), default="₹")
    unit_system: Mapped[str] = mapped_column(String(16), default="metric")
    overtime_hourly_rate: Mapped[float] = mapped_column(Float, default=380.0)
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    priority_weights: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    workforce_demographics_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    safety_boundary_note: Mapped[str] = mapped_column(
        Text,
        default="Advisory AI only. Never writes to PLC, SCADA, interlocks, or certified emergency systems.",
    )
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Zone(Base):
    __tablename__ = "zones"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    gx: Mapped[int] = mapped_column(Integer, default=0)
    gy: Mapped[int] = mapped_column(Integer, default=0)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)


class ProductionLine(Base):
    __tablename__ = "production_lines"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    short_code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), nullable=False)
    required_crew: Mapped[int] = mapped_column(Integer, default=4)
    rated_uph: Mapped[float] = mapped_column(Float, default=50.0)
    base_kw: Mapped[float] = mapped_column(Float, default=100.0)
    standby_frac: Mapped[float] = mapped_column(Float, default=0.3)
    uses_compressed_air: Mapped[bool] = mapped_column(Boolean, default=True)
    unit_name: Mapped[str] = mapped_column(String(64), default="units")
    status: Mapped[str] = mapped_column(String(32), default="running")  # running, degraded, stopped
    output_factor: Mapped[float] = mapped_column(Float, default=1.0)
    current_kw: Mapped[float] = mapped_column(Float, default=0.0)
    units_per_hour_actual: Mapped[float] = mapped_column(Float, default=0.0)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class UtilityAsset(Base):
    __tablename__ = "utility_assets"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(48), nullable=False)
    rated_kw: Mapped[float] = mapped_column(Float, default=0.0)
    owner_role: Mapped[str] = mapped_column(String(64), default="Maintenance Lead")
    state: Mapped[str] = mapped_column(String(32), default="normal")  # normal, warning, critical, action, offline
    config_version: Mapped[int] = mapped_column(Integer, default=1)


class AssetDependency(Base):
    __tablename__ = "asset_dependencies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    upstream_asset_id: Mapped[str] = mapped_column(ForeignKey("utility_assets.id"), nullable=False, index=True)
    downstream_asset_id: Mapped[str | None] = mapped_column(ForeignKey("utility_assets.id"), nullable=True)
    downstream_line_id: Mapped[str | None] = mapped_column(ForeignKey("production_lines.id"), nullable=True, index=True)
    dependency_type: Mapped[str] = mapped_column(String(48), default="feeds")
    criticality: Mapped[str] = mapped_column(String(32), default="critical")
    config_version: Mapped[int] = mapped_column(Integer, default=1)


class TagMapping(Base):
    __tablename__ = "tag_mappings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sensor_id e.g. S-AC-01-press
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("utility_assets.id"), nullable=False, index=True)
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), nullable=False)
    metric_key: Mapped[str] = mapped_column(String(32), nullable=False)
    source_protocol: Mapped[str] = mapped_column(String(32), default="OPC_UA_SIM")
    source_address: Mapped[str] = mapped_column(String(128), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    scale_factor: Mapped[float] = mapped_column(Float, default=1.0)
    nominal_value: Mapped[float] = mapped_column(Float, nullable=False)
    noise_sigma: Mapped[float] = mapped_column(Float, default=0.05)
    lo_limit: Mapped[float | None] = mapped_column(Float, nullable=True)
    hi_limit: Mapped[float | None] = mapped_column(Float, nullable=True)
    warn_lo: Mapped[float | None] = mapped_column(Float, nullable=True)
    warn_hi: Mapped[float | None] = mapped_column(Float, nullable=True)
    hysteresis: Mapped[float] = mapped_column(Float, default=0.1)
    rule_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    stale_after_s: Mapped[int] = mapped_column(Integer, default=15)
    config_version: Mapped[int] = mapped_column(Integer, default=1)


class ProductionOrder(Base):
    __tablename__ = "production_orders"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    line_id: Mapped[str] = mapped_column(ForeignKey("production_lines.id"), nullable=False, index=True)
    order_code: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_name: Mapped[str] = mapped_column(String(120), nullable=False)
    product_name: Mapped[str] = mapped_column(String(160), nullable=False)
    target_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_qty: Mapped[int] = mapped_column(Integer, default=0)
    due_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    urgency_tier: Mapped[str] = mapped_column(String(32), default="High")  # Critical, High, Standard
    urgency_weight: Mapped[float] = mapped_column(Float, default=1.5)
    revenue_per_hour_inr: Mapped[float] = mapped_column(Float, default=28000.0)
    status: Mapped[str] = mapped_column(String(32), default="In Progress")
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True)


class MeterBoundary(Base):
    __tablename__ = "meter_boundaries"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    meter_code: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_id: Mapped[str | None] = mapped_column(ForeignKey("utility_assets.id"), nullable=True)
    line_id: Mapped[str | None] = mapped_column(ForeignKey("production_lines.id"), nullable=True)
    boundary_type: Mapped[str] = mapped_column(String(48), default="line_feeder")  # main_feeder, line_feeder, asset_submeter
    supports_idle_calc: Mapped[bool] = mapped_column(Boolean, default=True)
    supports_mv: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
