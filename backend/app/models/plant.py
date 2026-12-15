from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utcnow
from app.db.base import Base


class Plant(Base):
    __tablename__ = "plants"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    short_name: Mapped[str] = mapped_column(String(64), nullable=False)
    manufacturing_type: Mapped[str] = mapped_column(String(120), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(8), nullable=False)
    currency_symbol: Mapped[str] = mapped_column(String(8), nullable=False)
    unit_system: Mapped[str] = mapped_column(String(16), nullable=False)
    overtime_hourly_rate: Mapped[float] = mapped_column(Float, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    priority_weights: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    workforce_demographics_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    safety_boundary_note: Mapped[str] = mapped_column(
        Text,
        default="Advisory AI only. Never writes to PLC, SCADA, interlocks, or certified emergency systems.",
    )
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False)
    operating_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="synthetic_development")
    production_source_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="mes")
    employee_analytics_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlantActionPolicy(Base):
    __tablename__ = "plant_action_policies"
    __table_args__ = (
        Index("uq_plant_action_policy_version", "plant_id", "action_kind", "version", unique=True),
        Index(
            "uq_plant_action_policy_current",
            "plant_id",
            "action_kind",
            unique=True,
            postgresql_where=text("is_current = true"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    action_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    tier: Mapped[int] = mapped_column(Integer, nullable=False)
    autonomy_mode: Mapped[str] = mapped_column(String(24), default="supervised", nullable=False)
    approver_roles: Mapped[list[str]] = mapped_column(JSONB, default=list)
    executor_roles: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    undo_window_seconds: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    changed_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    changed_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    change_reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlantConnector(Base):
    """Read-only external source connector configuration and sanitized health state."""

    __tablename__ = "plant_connectors"
    __table_args__ = (Index("uq_plant_connector_name", "plant_id", "name", unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    connector_type: Mapped[str] = mapped_column(String(32), nullable=False, default="opcua")
    endpoint_url: Mapped[str] = mapped_column(String(512), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    poll_interval_seconds: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    security_policy: Mapped[str] = mapped_column(String(64), default="Basic256Sha256", nullable=False)
    security_mode: Mapped[str] = mapped_column(String(24), default="SignAndEncrypt", nullable=False)
    username_env_var: Mapped[str | None] = mapped_column(String(96), nullable=True)
    password_env_var: Mapped[str | None] = mapped_column(String(96), nullable=True)
    client_certificate_env_var: Mapped[str | None] = mapped_column(String(96), nullable=True)
    private_key_env_var: Mapped[str | None] = mapped_column(String(96), nullable=True)
    server_certificate_env_var: Mapped[str | None] = mapped_column(String(96), nullable=True)
    next_poll_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_attempt_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_status: Mapped[str] = mapped_column(String(24), default="disabled", nullable=False)
    last_error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_by_role: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by_name: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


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
    required_crew: Mapped[int] = mapped_column(Integer, nullable=False)
    rated_uph: Mapped[float] = mapped_column(Float, nullable=False)
    base_kw: Mapped[float] = mapped_column(Float, nullable=False)
    standby_frac: Mapped[float] = mapped_column(Float, nullable=False)
    uses_compressed_air: Mapped[bool] = mapped_column(Boolean, nullable=False)
    unit_name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="unknown")  # running, degraded, stopped
    output_factor: Mapped[float] = mapped_column(Float, default=1.0)
    current_kw: Mapped[float | None] = mapped_column(Float)
    units_per_hour_actual: Mapped[float] = mapped_column(Float, default=0.0)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    state_source: Mapped[str | None] = mapped_column(String(120), nullable=True)
    state_observed_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_updated_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class UtilityAsset(Base):
    __tablename__ = "utility_assets"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plant_id: Mapped[str] = mapped_column(ForeignKey("plants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(48), nullable=False)
    rated_kw: Mapped[float] = mapped_column(Float, default=0.0)
    owner_role: Mapped[str] = mapped_column(String(64), default="Production Line Supervisor")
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
    connector_id: Mapped[str | None] = mapped_column(ForeignKey("plant_connectors.id"), nullable=True, index=True)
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
    revenue_per_hour: Mapped[float] = mapped_column(Float, default=28000.0)
    contribution_margin_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    margin_basis_reference: Mapped[str | None] = mapped_column(String(240), nullable=True)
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
