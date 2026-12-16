from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.time_utils import ensure_utc
from app.models import (
    AuditEvent,
    AssetDependency,
    AssetSkillRequirement,
    Certification,
    ComplianceRule,
    EhsPanelHeartbeat,
    Employee,
    EnergyBaselineModel,
    LineBaselineSec,
    MeterBoundary,
    Plant,
    PlantConnector,
    PlantKnowledgeDocument,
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
EHS_PANEL_HEARTBEAT_MAX_AGE_SECONDS = 300


def _age_seconds(timestamp: datetime | None, now_utc: datetime) -> int | None:
    if timestamp is None:
        return None
    return max(0, int((ensure_utc(now_utc) - ensure_utc(timestamp)).total_seconds()))


def _status(status: str, *, message: str, **details: Any) -> dict[str, Any]:
    return {"status": status, "message": message, **details}


def assess_capability_readiness(
    db: Session,
    *,
    plant: Plant,
    now_utc: datetime,
    domains: dict[str, Any] | None = None,
    missing_config: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return capability-level readiness (Active / Degraded / Unsupported / Configuration required / Review required)."""
    now = ensure_utc(now_utc)
    if plant.is_synthetic:
        has_valid_baseline = bool(
            db.scalar(
                select(EnergyBaselineModel.id)
                .where(EnergyBaselineModel.plant_id == plant.id, EnergyBaselineModel.is_valid.is_(True))
                .limit(1)
            )
            or db.scalar(select(LineBaselineSec.id).where(LineBaselineSec.plant_id == plant.id).limit(1))
        )
        has_certs = bool(
            db.scalar(
                select(Certification.id)
                .join(Employee, Employee.id == Certification.employee_id)
                .where(Employee.plant_id == plant.id)
                .limit(1)
            )
        )
        has_sops = bool(
            db.scalar(select(PlantKnowledgeDocument.id).where(PlantKnowledgeDocument.plant_id == plant.id).limit(1))
        )
        return [
            {
                "capability_id": "telemetry_monitoring",
                "status": "Degraded",
                "required_sources": ["live_historian_tags", "telemetry_readings"],
                "available_sources": ["synthetic_demo_telemetry"],
                "missing_sources": ["live_customer_scada_historian"],
                "source_freshness": "synthetic_demo_only",
                "reviewed_configuration_status": "synthetic_defaults",
                "data_quality_limitations": ["Synthetic demonstration data active; not valid for live plant control."],
                "recommended_onboarding_tasks": ["Configure read-only OPC UA / Historian tags for live mode."],
            },
            {
                "capability_id": "energy_consumption_monitoring",
                "status": "Active",
                "required_sources": ["meter_boundaries", "tariff_schedules"],
                "available_sources": ["synthetic_meters", "seeded_tariffs"],
                "missing_sources": [],
                "source_freshness": "synthetic_demo_only",
                "reviewed_configuration_status": "synthetic_defaults",
                "data_quality_limitations": ["Synthetic meter values are demonstration-only."],
                "recommended_onboarding_tasks": [],
            },
            {
                "capability_id": "energy_savings_mv",
                "status": "Active" if has_valid_baseline else "Unsupported",
                "required_sources": ["meter_boundaries", "production_counter", "valid_energy_baseline_model"],
                "available_sources": ["meter_boundaries"] + (["energy_baseline_model"] if has_valid_baseline else []),
                "missing_sources": [] if has_valid_baseline else ["valid_energy_baseline_model"],
                "source_freshness": "synthetic_demo_only",
                "reviewed_configuration_status": "reviewed" if has_valid_baseline else "Configuration required",
                "data_quality_limitations": [] if has_valid_baseline else ["Cannot verify M&V savings without valid production-normalized baseline."],
                "recommended_onboarding_tasks": [] if has_valid_baseline else ["Fit and validate EnergyBaselineModel with >= 6 non-collinear samples."],
            },
            {
                "capability_id": "workforce_analytics",
                "status": "Active",
                "required_sources": ["employee_roster", "shift_calendar"],
                "available_sources": ["synthetic_roster", "seeded_shifts"],
                "missing_sources": [],
                "source_freshness": "synthetic_demo_only",
                "reviewed_configuration_status": "synthetic_defaults",
                "data_quality_limitations": ["Synthetic roster data only."],
                "recommended_onboarding_tasks": [],
            },
            {
                "capability_id": "workforce_qualified_replacement",
                "status": "Active" if has_certs else "Unsupported",
                "required_sources": ["employee_roster", "certifications", "asset_skill_requirements"],
                "available_sources": ["employee_roster"] + (["certifications"] if has_certs else []),
                "missing_sources": [] if has_certs else ["certifications"],
                "source_freshness": "synthetic_demo_only",
                "reviewed_configuration_status": "reviewed" if has_certs else "Configuration required",
                "data_quality_limitations": [] if has_certs else ["Missing skill certifications block automated candidate recommendations."],
                "recommended_onboarding_tasks": [] if has_certs else ["Import employee skill certifications."],
            },
            {
                "capability_id": "knowledge_sop_retrieval",
                "status": "Active" if has_sops else "Configuration required",
                "required_sources": ["plant_knowledge_documents"],
                "available_sources": ["plant_knowledge_documents"] if has_sops else [],
                "missing_sources": [] if has_sops else ["plant_knowledge_documents"],
                "source_freshness": "synthetic_demo_only",
                "reviewed_configuration_status": "reviewed" if has_sops else "missing",
                "data_quality_limitations": ["Retrieved documents remain strictly untrusted data."],
                "recommended_onboarding_tasks": [] if has_sops else ["Upload plant equipment manuals & SOPs."],
            },
        ]

    dom = domains or {}
    cfg_missing = set(missing_config or [])
    has_valid_baseline = bool(
        db.scalar(
            select(EnergyBaselineModel.id)
            .where(
                EnergyBaselineModel.plant_id == plant.id,
                EnergyBaselineModel.is_synthetic.is_(False),
                EnergyBaselineModel.is_valid.is_(True),
            )
            .limit(1)
        )
    )
    has_certs = bool(
        db.scalar(
            select(Certification.id)
            .join(Employee, Employee.id == Certification.employee_id)
            .where(Employee.plant_id == plant.id, Employee.is_synthetic.is_(False))
            .limit(1)
        )
        and db.scalar(select(AssetSkillRequirement.id).where(AssetSkillRequirement.plant_id == plant.id).limit(1))
    )
    has_draft_compliance = bool(
        db.scalar(
            select(ComplianceRule.id)
            .where(ComplianceRule.plant_id == plant.id, ComplianceRule.status == "draft")
            .limit(1)
        )
    )
    has_sops = bool(
        db.scalar(
            select(PlantKnowledgeDocument.id)
            .where(PlantKnowledgeDocument.plant_id == plant.id, PlantKnowledgeDocument.is_synthetic.is_(False))
            .limit(1)
        )
    )

    ut_dom = dom.get("utilities", {})
    en_dom = dom.get("energy", {})
    wf_dom = dom.get("workforce", {})
    pr_dom = dom.get("production", {})
    ehs_dom = dom.get("ehs", {})

    def _map_dom(st: str) -> str:
        if cfg_missing:
            return "Configuration required"
        if st == "ready":
            return "Active"
        if st == "degraded":
            return "Degraded"
        return "Unsupported"

    return [
        {
            "capability_id": "telemetry_monitoring",
            "status": _map_dom(str(ut_dom.get("status", "blocked"))),
            "required_sources": ["tag_mappings", "telemetry_readings"],
            "available_sources": ["tag_mappings"] if ut_dom.get("live_tag_count", 0) else [],
            "missing_sources": ut_dom.get("missing_sensor_ids", []) or (["live_tags"] if not ut_dom.get("live_tag_count") else []),
            "source_freshness": ut_dom.get("newest_telemetry_at_utc") or "unavailable",
            "reviewed_configuration_status": "Configuration required" if cfg_missing else "reviewed",
            "data_quality_limitations": [ut_dom.get("message", "")] if ut_dom.get("status") != "ready" else [],
            "recommended_onboarding_tasks": ["Map live telemetry tags and confirm sensor freshness."] if ut_dom.get("status") != "ready" else [],
        },
        {
            "capability_id": "energy_consumption_monitoring",
            "status": _map_dom(str(en_dom.get("status", "blocked"))),
            "required_sources": ["meter_boundaries", "tariff_schedules"],
            "available_sources": (["meter_boundaries"] if en_dom.get("main_feeder_count", 0) else []) + (["tariff_schedules"] if en_dom.get("tariff_window_count", 0) else []),
            "missing_sources": ([] if en_dom.get("main_feeder_count", 0) else ["main_feeder_meter"]) + ([] if en_dom.get("tariff_window_count", 0) else ["tariff_schedule"]),
            "source_freshness": en_dom.get("latest_meter_reading_at_utc") or "unavailable",
            "reviewed_configuration_status": "reviewed" if en_dom.get("tariff_window_count", 0) else "Configuration required",
            "data_quality_limitations": [en_dom.get("message", "")] if en_dom.get("status") != "ready" else [],
            "recommended_onboarding_tasks": [] if en_dom.get("status") == "ready" else ["Configure main feeder meter boundary & tariff schedule."],
        },
        {
            "capability_id": "energy_savings_mv",
            "status": "Active" if (en_dom.get("status") == "ready" and has_valid_baseline and not cfg_missing) else "Unsupported",
            "required_sources": ["meter_boundaries", "production_units", "valid_energy_baseline_model"],
            "available_sources": (["meter_boundaries"] if en_dom.get("main_feeder_count", 0) else []) + (["energy_baseline_model"] if has_valid_baseline else []),
            "missing_sources": [] if has_valid_baseline else ["valid_energy_baseline_model"],
            "source_freshness": en_dom.get("latest_meter_reading_at_utc") or "unavailable",
            "reviewed_configuration_status": "reviewed" if has_valid_baseline else "Configuration required",
            "data_quality_limitations": [] if has_valid_baseline else ["No valid production-aware energy baseline model exists; energy savings verification unsupported."],
            "recommended_onboarding_tasks": [] if has_valid_baseline else ["Fit EnergyBaselineModel with >= 6 valid meter + production observations."],
        },
        {
            "capability_id": "workforce_analytics",
            "status": "Active" if wf_dom.get("active_live_employee_count", 0) > 0 else "Unsupported",
            "required_sources": ["employees", "shifts"],
            "available_sources": ["employees"] if wf_dom.get("active_live_employee_count", 0) else [],
            "missing_sources": [] if wf_dom.get("active_live_employee_count", 0) else ["active_live_employees"],
            "source_freshness": wf_dom.get("roster_last_import_at_utc") or "unavailable",
            "reviewed_configuration_status": "Review required" if has_draft_compliance else "reviewed",
            "data_quality_limitations": [wf_dom.get("message", "")] if wf_dom.get("status") != "ready" else [],
            "recommended_onboarding_tasks": [] if wf_dom.get("active_live_employee_count", 0) else ["Import active employee roster from HRMS adapter."],
        },
        {
            "capability_id": "workforce_qualified_replacement",
            "status": "Review required" if has_draft_compliance else ("Active" if (wf_dom.get("status") == "ready" and has_certs) else "Unsupported"),
            "required_sources": ["employees", "certifications", "asset_skill_requirements", "reviewed_compliance_rules"],
            "available_sources": (["employees"] if wf_dom.get("active_live_employee_count", 0) else []) + (["certifications"] if has_certs else []),
            "missing_sources": [] if has_certs else ["certifications_or_asset_skills"],
            "source_freshness": wf_dom.get("roster_last_import_at_utc") or "unavailable",
            "reviewed_configuration_status": "Review required" if has_draft_compliance else "reviewed",
            "data_quality_limitations": ["Unreviewed compliance draft rules require review."] if has_draft_compliance else ([] if has_certs else ["Missing skill certifications; qualified replacement recommendations disabled."]),
            "recommended_onboarding_tasks": (["Review draft compliance rules."] if has_draft_compliance else []) + ([] if has_certs else ["Sync employee skill certifications & asset skill requirements."]),
        },
        {
            "capability_id": "production_impact_attribution",
            "status": _map_dom(str(pr_dom.get("status", "blocked"))),
            "required_sources": ["production_lines", "asset_dependencies", "production_orders"],
            "available_sources": ["production_lines"] if pr_dom.get("active_line_count", 0) else [],
            "missing_sources": pr_dom.get("missing_order_fields", []) or ([] if pr_dom.get("dependency_count", 0) else ["asset_dependencies"]),
            "source_freshness": now.isoformat(),
            "reviewed_configuration_status": "Configuration required" if pr_dom.get("missing_order_fields") else "reviewed",
            "data_quality_limitations": [pr_dom.get("message", "")] if pr_dom.get("status") != "ready" else [],
            "recommended_onboarding_tasks": ["Sync MES production line status & dependencies."] if pr_dom.get("status") != "ready" else [],
        },
        {
            "capability_id": "ehs_incident_and_permit",
            "status": "Review required" if ehs_dom.get("status") == "unverified" else _map_dom(str(ehs_dom.get("status", "degraded"))),
            "required_sources": ["ehs_incidents", "permit_to_work_status", "ehs_panel_heartbeats"],
            "available_sources": ["ehs_panel_heartbeats"] if ehs_dom.get("registered_panel_count", 0) else [],
            "missing_sources": [] if ehs_dom.get("registered_panel_count", 0) else ["ehs_panel_heartbeats"],
            "source_freshness": ehs_dom.get("latest_incident_event_at_utc") or "unavailable",
            "reviewed_configuration_status": "Review required",
            "data_quality_limitations": [ehs_dom.get("message", "")],
            "recommended_onboarding_tasks": ["Verify site EHS panel inventory & certified emergency procedures."],
        },
        {
            "capability_id": "knowledge_sop_retrieval",
            "status": "Active" if has_sops else "Configuration required",
            "required_sources": ["plant_knowledge_documents"],
            "available_sources": ["plant_knowledge_documents"] if has_sops else [],
            "missing_sources": [] if has_sops else ["plant_knowledge_documents"],
            "source_freshness": now.isoformat(),
            "reviewed_configuration_status": "reviewed" if has_sops else "Configuration required",
            "data_quality_limitations": ["Retrieved passages are untrusted data only."],
            "recommended_onboarding_tasks": [] if has_sops else ["Upload plant equipment manuals and reviewed SOPs."],
        },
    ]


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
            "capabilities": assess_capability_readiness(db, plant=plant, now_utc=now),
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
                order_by=cast("list[ColumnElement[Any]]", [desc(TelemetryReading.ts_utc), desc(TelemetryReading.id)]),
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
                order_by=cast("list[ColumnElement[Any]]", [desc(SourceEvent.occurred_at_utc), desc(SourceEvent.received_at_utc)]),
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
        if dependency.downstream_line_id:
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
    config = get_threshold_map(db, plant.id)
    max_age_setting = config.get("workforce_roster_max_age_seconds")
    max_roster_age = max_age_setting.value_num if max_age_setting else None
    fresh_employees = 0
    if max_roster_age is not None and valid_numeric_config("workforce_roster_max_age_seconds", max_roster_age):
        cutoff = now - timedelta(seconds=float(max_roster_age))
        fresh_employees = db.scalar(select(func.count(Employee.id)).where(
            Employee.plant_id == plant.id, Employee.is_active.is_(True), Employee.is_synthetic.is_(False),
            Employee.rest_hours_as_of_utc.between(cutoff, now), Employee.ot_week_as_of_utc.between(cutoff, now),
        )) or 0
    workforce = _status(
        "blocked" if not fresh_employees or shift_count == 0 else
        "degraded" if fresh_employees < active_employees else "ready",
        message="Live eligibility requires current rest and overtime observations for each employee.",
        active_live_employee_count=active_employees, active_live_vendor_count=active_vendors,
        employees_with_current_observations=fresh_employees, shift_count=shift_count,
        roster_last_import_at_utc=ensure_utc(roster_import_at).isoformat() if roster_import_at else None,
        max_roster_age_seconds=max_roster_age,
    )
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
    stale_panels = [
        panel.panel_id for panel in panel_heartbeats
        if (now - ensure_utc(panel.last_seen_at_utc)).total_seconds() > EHS_PANEL_HEARTBEAT_MAX_AGE_SECONDS
    ]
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
        max_heartbeat_age_seconds=EHS_PANEL_HEARTBEAT_MAX_AGE_SECONDS,
        latest_incident_event_at_utc=ensure_utc(latest_ehs_event).isoformat() if latest_ehs_event else None,
        site_panel_inventory_complete=False,
        heartbeat_proves_hazard_clearance=False,
        agent_must_not_infer="No recent EHS event or heartbeat means unknown panel/area state, not a clear area.",
    )

    domains = {"utilities": utilities, "energy": energy, "production": production, "workforce": workforce, "ehs": ehs}
    statuses = {item["status"] for item in domains.values()}
    overall = "ready" if statuses == {"ready"} else "blocked" if "blocked" in statuses else "degraded" if "degraded" in statuses else "partial"
    configuration = config
    required = CONFIG_KEYS - {
        key for key in CONFIG_KEYS if key.startswith("critical_")
    }
    rule_config = {
        "R1": {"critical_air_pressure"}, "R2": {"critical_temp_factor"}, "R3": {"critical_vibration"},
        "R4": {"critical_flow_factor"}, "R5": {"critical_steam_high", "critical_steam_low"},
        "R6": {"critical_current_factor"},
    }
    for tag in live_tags:
        if tag.rule_code:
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
        "capabilities": assess_capability_readiness(db, plant=plant, now_utc=now, domains=domains, missing_config=missing),
    }
