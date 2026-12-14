from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import (
    AuditEvent,
    AssetDependency,
    EhsPanelHeartbeat,
    Employee,
    LineBaselineSec,
    MeterBoundary,
    Plant,
    PlantConnector,
    ProductionLine,
    ProductionOrder,
    Shift,
    SourceEvent,
    TagMapping,
    TariffSchedule,
    TelemetryReading,
    Vendor,
)
from app.services.config_service import CONFIG_KEYS, PRIORITY_WEIGHT_KEYS, get_threshold_map, valid_numeric_config

LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS = 300
LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS = 26 * 60 * 60


def _age_seconds(timestamp: datetime | None, now_utc: datetime) -> int | None:
    if timestamp is None:
        return None
    return max(0, int((ensure_utc(now_utc) - ensure_utc(timestamp)).total_seconds()))


def _status(status: str, *, message: str, **details: Any) -> dict[str, Any]:
    return {"status": status, "message": message, **details}


def assess_plant_data_readiness(db: Session, *, plant: Plant, now_utc: datetime) -> dict[str, Any]:
    """Summarize whether each domain has enough fresh, plant-owned evidence for live decisions."""
    now = ensure_utc(now_utc)
    if plant.is_synthetic:
        return {
            "plant_id": plant.id,
            "mode": "synthetic",
            "assessed_at_utc": now.isoformat(),
            "overall_status": "synthetic_development",
            "agent_policy": "Synthetic evidence may support development and replay only.",
            "domains": {name: _status("synthetic", message="Development fixtures are active; this is not a live-plant readiness claim.") for name in ("utilities", "energy", "production", "workforce", "ehs")},
        }

    live_tags = db.scalars(
        select(TagMapping).where(
            TagMapping.plant_id == plant.id,
            ~TagMapping.source_protocol.ilike("%SIM%"),
        )
    ).all()
    ranked_readings = (
        select(
            TelemetryReading.sensor_id.label("sensor_id"),
            TelemetryReading.ts_utc.label("ts_utc"),
            TelemetryReading.quality_flag.label("quality_flag"),
            func.row_number().over(
                partition_by=TelemetryReading.sensor_id,
                order_by=(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id)),
            ).label("row_number"),
        )
        .where(TelemetryReading.plant_id == plant.id, TelemetryReading.is_synthetic.is_(False))
        .subquery()
    )
    latest_readings = {
        row.sensor_id: row
        for row in db.execute(select(ranked_readings).where(ranked_readings.c.row_number == 1)).all()
    }
    fresh_sensor_ids: set[str] = set()
    stale_sensor_ids: set[str] = set()
    missing_sensor_ids: set[str] = set()
    newest_telemetry: datetime | None = None
    for tag in live_tags:
        sample = latest_readings.get(tag.id)
        if not sample:
            missing_sensor_ids.add(tag.id)
            continue
        newest_telemetry = max(newest_telemetry, ensure_utc(sample.ts_utc)) if newest_telemetry else ensure_utc(sample.ts_utc)
        age = _age_seconds(sample.ts_utc, now)
        if sample.quality_flag == "good" and age is not None and age <= tag.stale_after_s:
            fresh_sensor_ids.add(tag.id)
        else:
            stale_sensor_ids.add(tag.id)

    connectors = db.scalars(select(PlantConnector).where(PlantConnector.plant_id == plant.id)).all()
    enabled_connectors = [connector for connector in connectors if connector.enabled]
    bad_connectors = [connector.name for connector in enabled_connectors if connector.health_status not in {"healthy", "disabled"}]
    if not live_tags:
        utilities = _status("blocked", message="No live sensor mappings are configured.", live_sensor_count=0, fresh_sensor_count=0, stale_sensor_ids=[], missing_sensor_ids=[])
    elif not fresh_sensor_ids:
        utilities = _status(
            "blocked",
            message="No configured live sensor currently has a good sample within its staleness limit.",
            live_sensor_count=len(live_tags), fresh_sensor_count=0,
            stale_sensor_ids=sorted(stale_sensor_ids), missing_sensor_ids=sorted(missing_sensor_ids),
            enabled_connector_count=len(enabled_connectors), unhealthy_connectors=bad_connectors,
        )
    elif stale_sensor_ids or bad_connectors:
        utilities = _status(
            "degraded", message="Some live telemetry or enabled connector health checks are degraded.",
            live_sensor_count=len(live_tags), fresh_sensor_count=len(fresh_sensor_ids),
            stale_sensor_ids=sorted(stale_sensor_ids), missing_sensor_ids=sorted(missing_sensor_ids),
            enabled_connector_count=len(enabled_connectors), unhealthy_connectors=bad_connectors,
        )
    else:
        utilities = _status(
            "ready", message="All configured live sensors have a good, fresh sample.",
            live_sensor_count=len(live_tags), fresh_sensor_count=len(fresh_sensor_ids),
            newest_sample_at_utc=newest_telemetry.isoformat() if newest_telemetry else None,
            enabled_connector_count=len(enabled_connectors), unhealthy_connectors=[],
        )

    live_lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant.id, ProductionLine.is_synthetic.is_(False))).all()
    live_orders = db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == plant.id, ProductionOrder.is_synthetic.is_(False))).all()
    fresh_lines = [line for line in live_lines if line.source_updated_at_utc and (now - ensure_utc(line.source_updated_at_utc)).total_seconds() <= LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS]
    latest_production_event = db.scalar(
        select(func.max(SourceEvent.occurred_at_utc)).where(
            SourceEvent.plant_id == plant.id,
            SourceEvent.source_domain == "production",
            SourceEvent.is_synthetic.is_(False),
            SourceEvent.dedupe_status == "accepted",
        )
    )
    latest_line_events = (
        select(
            SourceEvent.line_id.label("line_id"),
            SourceEvent.occurred_at_utc.label("occurred_at_utc"),
            SourceEvent.payload.label("payload"),
            func.row_number().over(
                partition_by=SourceEvent.line_id,
                order_by=(desc(SourceEvent.occurred_at_utc), desc(SourceEvent.received_at_utc)),
            ).label("row_number"),
        )
        .where(
            SourceEvent.plant_id == plant.id,
            SourceEvent.source_domain == "production",
            SourceEvent.is_synthetic.is_(False),
            SourceEvent.dedupe_status == "accepted",
            SourceEvent.line_id.is_not(None),
        )
        .subquery()
    )
    latest_line_states = {
        row.line_id: row
        for row in db.execute(select(latest_line_events).where(latest_line_events.c.row_number == 1)).all()
    }
    fresh_lines = []
    stale_or_missing_line_ids = []
    for line in live_lines:
        event = latest_line_states.get(line.id)
        snapshot = event.payload if event else {}
        age = _age_seconds(event.occurred_at_utc, now) if event else None
        complete = (
            isinstance(snapshot, dict)
            and snapshot.get("status") in {"running", "degraded", "stopped"}
            and snapshot.get("units_per_hour_actual") is not None
            and snapshot.get("output_factor") is not None
        )
        if complete and age is not None and age <= LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS:
            fresh_lines.append(line)
        else:
            stale_or_missing_line_ids.append(line.id)
    if not live_lines or not live_orders:
        production = _status("blocked", message="Live production lines and order snapshots are both required.", live_line_count=len(live_lines), live_order_count=len(live_orders), current_line_count=len(fresh_lines), max_state_age_seconds=LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS)
    elif not fresh_lines:
        production = _status("unverified", message="Production topology and orders exist, but no line has a recent MES state snapshot.", live_line_count=len(live_lines), live_order_count=len(live_orders), current_line_count=0, latest_mes_event_at_utc=ensure_utc(latest_production_event).isoformat() if latest_production_event else None, max_state_age_seconds=LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS)
    elif len(fresh_lines) < len(live_lines):
        production = _status("degraded", message="Some live lines have no recent, complete MES state snapshot.", live_line_count=len(live_lines), live_order_count=len(live_orders), current_line_count=len(fresh_lines), stale_or_missing_line_ids=sorted(stale_or_missing_line_ids), latest_mes_event_at_utc=ensure_utc(latest_production_event).isoformat() if latest_production_event else None, max_state_age_seconds=LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS)
    else:
        production = _status("ready", message="Every configured live line has a recent, complete MES state snapshot.", live_line_count=len(live_lines), live_order_count=len(live_orders), current_line_count=len(fresh_lines), latest_mes_event_at_utc=ensure_utc(latest_production_event).isoformat() if latest_production_event else None, max_state_age_seconds=LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS)

    meter_boundaries = db.scalars(select(MeterBoundary).where(MeterBoundary.plant_id == plant.id)).all()
    mv_meters = [meter for meter in meter_boundaries if meter.supports_mv]
    line_meter_assets: dict[str, set[str]] = {}
    for dependency in db.scalars(select(AssetDependency).where(AssetDependency.plant_id == plant.id, AssetDependency.downstream_line_id.is_not(None))).all():
        line_meter_assets.setdefault(dependency.downstream_line_id, set()).add(dependency.upstream_asset_id)
    live_load_tags = [tag for tag in live_tags if tag.metric_key.lower() in {"load", "kw", "power"}]
    fresh_mv_meters = []
    for meter in mv_meters:
        mapped_assets = {meter.asset_id} if meter.asset_id else line_meter_assets.get(meter.line_id or "", set())
        if any(tag.asset_id in mapped_assets and tag.id in fresh_sensor_ids for tag in live_load_tags):
            fresh_mv_meters.append(meter)
    baseline_rows = db.scalars(select(LineBaselineSec).where(LineBaselineSec.plant_id == plant.id)).all()
    baseline_line_ids = {row.line_id for row in baseline_rows}
    uncovered_lines = sorted(line.id for line in live_lines if line.id not in baseline_line_ids)
    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant.id)).all()
    energy_blockers = []
    if not mv_meters:
        energy_blockers.append("No meter boundary is configured for measurement and verification.")
    if uncovered_lines:
        energy_blockers.append("Line baselines are missing for one or more live lines.")
    if not fresh_mv_meters:
        energy_blockers.append("No measurement-and-verification meter boundary has a fresh mapped load/power sample.")
    elif len(fresh_mv_meters) < len(mv_meters):
        energy_blockers.append("One or more measurement-and-verification boundaries lack a fresh mapped load/power sample.")
    if energy_blockers:
        energy_status = (
            "blocked" if not mv_meters or uncovered_lines else
            "unverified" if not fresh_mv_meters else "degraded"
        )
        energy = _status(energy_status, message="Energy measurement readiness has unresolved evidence gaps.", mv_meter_count=len(mv_meters), fresh_meter_count=len(fresh_mv_meters), baseline_line_count=len(baseline_line_ids), uncovered_line_ids=uncovered_lines, tariff_schedule_count=len(tariffs), fresh_live_sensor_count=len(fresh_sensor_ids), blockers=energy_blockers, financial_valuation_available=bool(tariffs))
    else:
        energy = _status("ready", message="All measurement-and-verification meter boundaries and line baselines have current mapped readings.", mv_meter_count=len(mv_meters), fresh_meter_count=len(fresh_mv_meters), baseline_line_count=len(baseline_line_ids), uncovered_line_ids=[], tariff_schedule_count=len(tariffs), fresh_live_sensor_count=len(fresh_sensor_ids), blockers=[], financial_valuation_available=bool(tariffs), valuation_note=None if tariffs else "No site tariff configured; avoidable kWh may be assessed without currency valuation.")

    active_employees = db.scalar(select(func.count(Employee.id)).where(Employee.plant_id == plant.id, Employee.is_active.is_(True), Employee.is_synthetic.is_(False))) or 0
    active_vendors = db.scalar(select(func.count(Vendor.id)).where(Vendor.plant_id == plant.id, Vendor.active.is_(True), Vendor.is_synthetic.is_(False))) or 0
    shift_count = db.scalar(select(func.count(Shift.id)).where(Shift.plant_id == plant.id)) or 0
    roster_import_at = db.scalar(
        select(AuditEvent.created_at_utc).where(
            AuditEvent.plant_id == plant.id,
            AuditEvent.kind == "workforce_roster_import",
        ).order_by(desc(AuditEvent.created_at_utc)).limit(1)
    )
    roster_age = _age_seconds(roster_import_at, now) if roster_import_at else None
    if active_employees == 0 or shift_count == 0:
        workforce = _status("blocked", message="A live active roster and at least one shift are required.", active_live_employee_count=active_employees, active_live_vendor_count=active_vendors, shift_count=shift_count, roster_last_import_at_utc=ensure_utc(roster_import_at).isoformat() if roster_import_at else None)
    elif roster_age is None:
        workforce = _status("unverified", message="Roster rows exist, but no successful live roster import is recorded in the audit history.", active_live_employee_count=active_employees, active_live_vendor_count=active_vendors, shift_count=shift_count, roster_last_import_at_utc=None)
    elif roster_age > LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS:
        workforce = _status("degraded", message="Live roster import is older than the configured 26-hour freshness window.", active_live_employee_count=active_employees, active_live_vendor_count=active_vendors, shift_count=shift_count, roster_last_import_at_utc=ensure_utc(roster_import_at).isoformat(), roster_age_seconds=roster_age, max_roster_age_seconds=LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS)
    else:
        workforce = _status("ready", message="Live roster and shift configuration are present and the roster import is current.", active_live_employee_count=active_employees, active_live_vendor_count=active_vendors, shift_count=shift_count, roster_last_import_at_utc=ensure_utc(roster_import_at).isoformat(), roster_age_seconds=roster_age, max_roster_age_seconds=LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS)
    vendor_import_at = db.scalar(
        select(AuditEvent.created_at_utc).where(
            AuditEvent.plant_id == plant.id,
            AuditEvent.kind == "workforce_vendor_import",
        ).order_by(desc(AuditEvent.created_at_utc)).limit(1)
    )
    vendor_age = _age_seconds(vendor_import_at, now) if vendor_import_at else None
    workforce["vendor_last_import_at_utc"] = ensure_utc(vendor_import_at).isoformat() if vendor_import_at else None
    if active_vendors and (vendor_age is None or vendor_age > LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS):
        workforce["status"] = "degraded" if workforce["status"] == "ready" else workforce["status"]
        workforce["message"] = "Contractor vendors exist but their last live import is missing or older than 26 hours."
        workforce["vendor_roster_age_seconds"] = vendor_age
        workforce["max_roster_age_seconds"] = LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS

    latest_ehs_event = db.scalar(
        select(func.max(SourceEvent.occurred_at_utc)).where(
            SourceEvent.plant_id == plant.id,
            SourceEvent.source_domain == "ehs",
            SourceEvent.is_synthetic.is_(False),
            SourceEvent.dedupe_status == "accepted",
        )
    )
    panel_heartbeats = db.scalars(select(EhsPanelHeartbeat).where(EhsPanelHeartbeat.plant_id == plant.id)).all()
    stale_panels = [panel.panel_id for panel in panel_heartbeats if (now - ensure_utc(panel.last_seen_at_utc)).total_seconds() > 300]
    fault_panels = [panel.panel_id for panel in panel_heartbeats if panel.reported_state != "connected"]
    ehs_status = "unverified" if not panel_heartbeats or not stale_panels and not fault_panels else "degraded"
    ehs = _status(
        ehs_status,
        message=(
            "No read-only panel heartbeat has been received; event silence cannot establish panel health."
            if not panel_heartbeats else
            "All registered panels recently reported connected, but site inventory completeness and hazard clearance remain unverified."
            if ehs_status == "unverified" else
            "One or more registered panels have a stale heartbeat or reported communication fault."
        ),
        registered_panel_count=len(panel_heartbeats),
        stale_panel_ids=sorted(stale_panels),
        communication_fault_panel_ids=sorted(fault_panels),
        connected_panel_count=sum(1 for panel in panel_heartbeats if panel.reported_state == "connected" and panel.panel_id not in stale_panels),
        max_heartbeat_age_seconds=300,
        latest_incident_event_at_utc=ensure_utc(latest_ehs_event).isoformat() if latest_ehs_event else None,
        site_panel_inventory_complete=False,
        heartbeat_proves_hazard_clearance=False,
        agent_must_not_infer="No recent EHS event or heartbeat means unknown panel/area state, not a clear area.",
    )

    domains = {"utilities": utilities, "energy": energy, "production": production, "workforce": workforce, "ehs": ehs}
    statuses = {item["status"] for item in domains.values()}
    overall = "ready" if statuses == {"ready"} else "blocked" if "blocked" in statuses else "degraded" if "degraded" in statuses else "partial"
    configuration = get_threshold_map(db, plant.id)
    required = CONFIG_KEYS - {
        key for key in CONFIG_KEYS if key.startswith("critical_")
    }
    rule_config = {
        "R1": {"critical_air_pressure"}, "R2": {"critical_temp_factor"}, "R3": {"critical_vibration"},
        "R4": {"critical_flow_factor"}, "R5": {"critical_steam_high", "critical_steam_low"},
        "R6": {"critical_current_factor"},
    }
    for tag in live_tags:
        required.update(rule_config.get(tag.rule_code, ()))
    missing = sorted(
        key for key in required if key not in configuration or not valid_numeric_config(key, configuration[key].value_num)
    )
    if any(key not in (plant.priority_weights or {}) for key in PRIORITY_WEIGHT_KEYS):
        missing.append("priority_weights")
    if missing:
        overall = "blocked"
    return {
        "plant_id": plant.id,
        "mode": "live",
        "assessed_at_utc": now.isoformat(),
        "overall_status": overall,
        "missing_configuration_keys": missing,
        "agent_policy": "Use only current plant-owned evidence; unknown or stale state must be stated as unknown and must not be interpreted as safe, normal, or recovered.",
        "domains": domains,
    }
