from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.time_utils import utcnow
from app.models import (
    ActionCommitment,
    ActionTrackRecord,
    Alarm,
    AgentExecutionRun,
    AgentFinding,
    AgentRunStep,
    AppRolePermission,
    AppUser,
    ApprovalRecord,
    AssetDependency,
    CaseEvent,
    CaseImpactEntry,
    CmmsWorkRequestDraft,
    Certification,
    CopilotMessage,
    CopilotSession,
    DataQualityEvent,
    EhsAssuranceRecord,
    EhsIncident,
    EhsRiskMatrix,
    Employee,
    EmployeeSkill,
    EnergyBaselineModel,
    EnergyBaselineMv,
    EnergyMvWindowEvidence,
    EquipmentConditionRecord,
    EventIngestJob,
    EvidenceRef,
    IncidentCase,
    LineBaselineSec,
    LineStateTransition,
    LiveStreamOutbox,
    LiveStreamWatermark,
    MaintenanceHistorySeed,
    ManualIssueReport,
    ManualProductionObservation,
    MeterBoundary,
    Notification,
    NotificationDelivery,
    Plant,
    PlantActionPolicy,
    PayrollSettlement,
    PermitToWorkStatus,
    ProactiveBrief,
    ProductionLine,
    ProductionOrder,
    RecoveryVerificationWindow,
    RuleThreshold,
    SafetyHistorySeed,
    ShadowDecision,
    ScheduledJob,
    Shift,
    ShiftHandover,
    SimulationRun,
    SourceEvent,
    TagMapping,
    TariffSchedule,
    TelemetryReading,
    UtilityAsset,
    Vendor,
    VerificationRecord,
    WorkAction,
    WorkforceAbsenceRecord,
    WorkforceAttritionRecord,
    WorkforceCandidateEval,
    Zone,
)

SEED_FILE = Path(__file__).resolve().parent / "datasets_seed.json"

DEFAULT_RANKING_WEIGHTS = {
    "safety": 0.25,
    "production_impact": 0.25,
    "order_urgency": 0.18,
    "downtime": 0.14,
    "cost": 0.10,
    "confidence": 0.08,
}

DEFAULT_ACTION_POLICIES = [
    ("notify_owner", 0, [], 0),
    ("open_or_correlate_case", 0, [], 0),
    ("record_evidence", 0, [], 0),
    ("create_pending_mv_record", 0, [], 0),
    ("schedule_recheck", 0, [], 0),
    ("prod_restart_check", 0, [], 0),
    ("tag_data_quality", 0, [], 0),
    ("reassign_followup", 1, [], 300),
    ("equipment_isolation", 3, ["Plant Manager", "Production Line Supervisor"], 0),
    ("overtime", 3, ["Plant Manager", "Workforce Coordinator"], 0),
    ("reassignment", 2, ["Production Line Supervisor", "Workforce Coordinator"], 0),
    ("schedule_change", 3, ["Plant Manager", "Production Line Supervisor"], 0),
    ("vendor_dispatch", 3, ["Plant Manager", "Workforce Coordinator"], 0),
    ("repair_downtime", 3, ["Plant Manager", "Production Line Supervisor"], 0),
    ("repair_execution", 3, ["Plant Manager", "Production Line Supervisor"], 0),
    ("ehs_clearance", 4, ["Production Line Supervisor"], 0),
    ("ehs_hazard_clearance", 4, ["Production Line Supervisor"], 0),
    # Operational work-action kinds use the same policy gate as their synthetic demo workflows.
    ("ut_restore", 3, ["Plant Manager", "Production Line Supervisor"], 0),
    ("wf_assign", 2, ["Production Line Supervisor", "Workforce Coordinator"], 0),
    ("wf_replace", 2, ["Production Line Supervisor", "Workforce Coordinator"], 0),
    ("ehs_capa", 4, ["Production Line Supervisor"], 0),
    ("en_standby_cut", 2, ["Production Line Supervisor"], 0),
    ("en_air_leak_repair", 2, ["Production Line Supervisor"], 0),
    ("en_tou_shift", 2, ["Production Line Supervisor"], 0),
    ("en_pf_correction", 2, ["Production Line Supervisor"], 0),
    ("plc_write", 4, [], 0),
    ("scada_control", 4, [], 0),
    ("interlock_override", 4, [], 0),
]

_SYNTHETIC_EXECUTOR_ROLES = {
    "equipment_isolation": ["Production Line Supervisor"],
    "overtime": ["Workforce Coordinator"],
    "reassignment": ["Workforce Coordinator"],
    "schedule_change": ["Production Line Supervisor"],
    "vendor_dispatch": ["Workforce Coordinator"],
    "repair_downtime": ["Production Line Supervisor"],
    "repair_execution": ["Production Line Supervisor"],
    "ehs_clearance": ["Production Line Supervisor"],
    "ehs_hazard_clearance": ["Production Line Supervisor"],
    "ut_restore": ["Production Line Supervisor"],
    "wf_assign": ["Workforce Coordinator"],
    "wf_replace": ["Workforce Coordinator"],
    "ehs_capa": ["Production Line Supervisor"],
    "en_standby_cut": ["Production Line Supervisor"],
    "en_air_leak_repair": ["Production Line Supervisor"],
    "en_tou_shift": ["Production Line Supervisor"],
    "en_pf_correction": ["Production Line Supervisor"],
    "reassign_followup": ["Workforce Coordinator"],
    "prod_restart_check": ["Production Line Supervisor"],
}


def _seed_action_policies(db: Session, plant_id: str) -> None:
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        return
    current_policies = db.scalars(select(PlantActionPolicy).where(
        PlantActionPolicy.plant_id == plant_id,
        PlantActionPolicy.is_current.is_(True),
    )).all()
    existing = {policy.action_kind for policy in current_policies}
    for policy in current_policies:
        demo_roles = _SYNTHETIC_EXECUTOR_ROLES.get(policy.action_kind)
        if demo_roles and not policy.executor_roles:
            policy.executor_roles = list(demo_roles)
    for action_kind, tier, approver_roles, undo_window in DEFAULT_ACTION_POLICIES:
        if action_kind in existing:
            continue
        db.add(PlantActionPolicy(
            id=str(uuid.uuid4()), plant_id=plant_id, action_kind=action_kind,
            tier=tier, approver_roles=approver_roles, undo_window_seconds=undo_window,
            executor_roles=_SYNTHETIC_EXECUTOR_ROLES.get(action_kind, []),
            version=1, is_current=True, changed_by_role="System", changed_by_name="Synthetic plant seed",
            change_reason="Initial synthetic development policy using canonical personas.",
        ))

SIM_BASE_UTC = datetime(2026, 12, 9, 4, 15, 0, tzinfo=timezone.utc)  # 09:45 IST


def _parse_sheet(raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not raw_rows or len(raw_rows) < 2:
        return []
    header = raw_rows[0]
    out: list[dict[str, Any]] = []
    for row in raw_rows[1:]:
        item: dict[str, Any] = {}
        for col_letter, col_name in header.items():
            if col_name:
                item[str(col_name)] = row.get(col_letter)
        out.append(item)
    return out


def _as_float(v: Any, default: float | None = None) -> float | None:
    if v is None or v == "":
        return default
    return float(v)


def _as_int(v: Any, default: int = 0) -> int:
    if v is None or v == "":
        return default
    return int(float(v))


def _as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in {"yes", "true", "1", "y"}


def _seed_role_permissions(db: Session, plant_id: str) -> None:
    role_perms = [
        ("Workforce Coordinator", "Workforce", 0, True, True, False, ["operations", "incident", "workforce", "actions", "handover"]),
        ("Production Line Supervisor", "Supervisor", 1, True, True, False, ["operations", "incident", "actions", "recovery", "energy", "workforce", "ehs", "handover"]),
        ("Plant Manager", "Manager", 2, True, True, True, ["operations", "incident", "actions", "recovery", "energy", "workforce", "ehs", "handover", "admin"]),
    ]
    for r, grp, lvl, cappr, cexec, ccfg, scr in role_perms:
        db.add(
            AppRolePermission(
                plant_id=plant_id,
                role=r,
                ui_group=grp,
                approval_level=lvl,
                can_approve=cappr,
                can_execute_actions=cexec,
                can_edit_config=ccfg,
                allowed_screens=scr,
            )
        )


def _seed_second_plant(db: Session) -> None:
    """Seed a second configurable plant profile (PL-02, USD, America/Chicago) idempotently."""
    if db.get(Plant, "PL-02"):
        # Ensure newer synthetic PL-02 records exist when upgrading an already-seeded DB
        if not db.get(UtilityAsset, "P2-AC-02"):
            db.add(UtilityAsset(id="P2-AC-02", plant_id="PL-02", name="Standby Air Header P2-AC-02 (Unmetered)", zone_id="P2-Z03", asset_type="compressor", owner_role="Production Line Supervisor", state="normal"))
            db.flush()
        if not db.get(MeterBoundary, "MTR-P2-AC-02"):
            db.add(MeterBoundary(id="MTR-P2-AC-02", plant_id="PL-02", meter_code="EM-P2-AC-02", asset_id="P2-AC-02", boundary_type="asset_submeter", supports_idle_calc=False, supports_mv=False, notes="Unmetered branch estimate only — does not support verified M&V"))
        if not db.get(Employee, "P2-E004"):
            db.add(Employee(id="P2-E004", plant_id="PL-02", name="Taylor Morgan", role="Press Operator", department="Production", line_id="P2-LN-2", shift_id="P2-SH-A", ot_week_hours=6.0, hours_since_last_shift=14.0, weekly_off=True))
            db.flush()
            db.add(EmployeeSkill(employee_id="P2-E004", skill_name="Press Operation", level=4))
        if not db.get(Employee, "P2-E005"):
            db.add(Employee(id="P2-E005", plant_id="PL-02", name="Samira Patel", role="Utility Operator", department="Utilities", shift_id="P2-SH-A", ot_week_hours=15.0, hours_since_last_shift=8.0))
            db.flush()
            db.add_all([
                EmployeeSkill(employee_id="P2-E005", skill_name="Compressor Maintenance", level=3),
                EmployeeSkill(employee_id="P2-E005", skill_name="LOTO", level=3),
            ])
        _seed_vendors_absences_attrition(db, "PL-02")
        return

    plant = Plant(
        id="PL-02",
        name="Apex Automotive Stamping — Plant 02 (Synthetic)",
        short_name="Plant 02",
        manufacturing_type="Automotive Stamping & Press Operations (Synthetic Demo)",
        timezone="America/Chicago",
        currency_code="USD",
        currency_symbol="$",
        unit_system="metric",
        overtime_hourly_rate=42.0,
        config_version=1,
        priority_weights=DEFAULT_RANKING_WEIGHTS,
        workforce_demographics_approved=True,
        is_synthetic=True,
    )
    db.add(plant)
    db.flush()

    zones = [
        Zone(id="P2-Z01", plant_id="PL-02", name="Stamping Press Bay 1", kind="line", gx=0, gy=0, line_id="P2-LN-1"),
        Zone(id="P2-Z02", plant_id="PL-02", name="Robotic Weld Line 2", kind="line", gx=1, gy=0, line_id="P2-LN-2"),
        Zone(id="P2-Z03", plant_id="PL-02", name="Compressed Air House", kind="utility", gx=2, gy=0),
        Zone(id="P2-Z04", plant_id="PL-02", name="Main Substation", kind="utility", gx=3, gy=0),
    ]
    db.add_all(zones)
    db.flush()

    lines = [
        ProductionLine(
            id="P2-LN-1",
            plant_id="PL-02",
            short_code="P1",
            name="Press Line 1 — Fender Stamping",
            zone_id="P2-Z01",
            required_crew=6,
            rated_uph=85.0,
            base_kw=420.0,
            standby_frac=0.26,
            uses_compressed_air=True,
            unit_name="panels",
            status="running",
            output_factor=1.0,
            current_kw=310.8,
            units_per_hour_actual=85.0,
        ),
        ProductionLine(
            id="P2-LN-2",
            plant_id="PL-02",
            short_code="P2",
            name="Weld Line 2 — Chassis Subframe",
            zone_id="P2-Z02",
            required_crew=5,
            rated_uph=50.0,
            base_kw=260.0,
            standby_frac=0.28,
            uses_compressed_air=True,
            unit_name="frames",
            status="running",
            output_factor=1.0,
            current_kw=192.4,
            units_per_hour_actual=50.0,
        ),
    ]
    db.add_all(lines)
    db.flush()

    assets = [
        UtilityAsset(id="P2-AC-01", plant_id="PL-02", name="Centrifugal Compressor P2-AC-01", zone_id="P2-Z03", asset_type="compressor", owner_role="Production Line Supervisor", state="normal"),
        UtilityAsset(id="P2-AC-02", plant_id="PL-02", name="Standby Air Header P2-AC-02 (Unmetered)", zone_id="P2-Z03", asset_type="compressor", owner_role="Production Line Supervisor", state="normal"),
        UtilityAsset(id="P2-LP1-PNL", plant_id="PL-02", name="Press Line 1 Feeder Panel", zone_id="P2-Z01", asset_type="panel", owner_role="Production Line Supervisor", state="normal"),
        UtilityAsset(id="P2-LP2-PNL", plant_id="PL-02", name="Weld Line 2 Feeder Panel", zone_id="P2-Z02", asset_type="panel", owner_role="Production Line Supervisor", state="normal"),
    ]
    db.add_all(assets)
    db.flush()

    db.add_all([
        AssetDependency(plant_id="PL-02", upstream_asset_id="P2-AC-01", downstream_line_id="P2-LN-1", dependency_type="compressed_air_supply", criticality="critical"),
        AssetDependency(plant_id="PL-02", upstream_asset_id="P2-AC-01", downstream_line_id="P2-LN-2", dependency_type="compressed_air_supply", criticality="critical"),
    ])

    db.add_all([
        TagMapping(id="S-P2-AC-01-press", plant_id="PL-02", asset_id="P2-AC-01", zone_id="P2-Z03", metric_key="press", source_protocol="OPC_UA_SIM", source_address="ns=3;s=P2.AC01.press", unit="bar", nominal_value=7.4, noise_sigma=0.05, lo_limit=6.2, hi_limit=8.8, warn_lo=6.5, warn_hi=8.3, hysteresis=0.15, rule_code="R1", stale_after_s=15),
        TagMapping(id="S-P2-AC-01-load", plant_id="PL-02", asset_id="P2-AC-01", zone_id="P2-Z03", metric_key="load", source_protocol="OPC_UA_SIM", source_address="ns=3;s=P2.AC01.load", unit="kW", nominal_value=145.0, noise_sigma=3.0, stale_after_s=15),
        TagMapping(id="S-P2-LP1-PNL-load", plant_id="PL-02", asset_id="P2-LP1-PNL", zone_id="P2-Z01", metric_key="load", source_protocol="MODBUS_SIM", source_address="40101", unit="kW", nominal_value=310.0, noise_sigma=5.0, stale_after_s=15),
        TagMapping(id="S-P2-LP2-PNL-load", plant_id="PL-02", asset_id="P2-LP2-PNL", zone_id="P2-Z02", metric_key="load", source_protocol="MODBUS_SIM", source_address="40102", unit="kW", nominal_value=192.0, noise_sigma=4.0, stale_after_s=15),
        TagMapping(id="S-P2-LP1-PNL-pf", plant_id="PL-02", asset_id="P2-LP1-PNL", zone_id="P2-Z01", metric_key="pf", source_protocol="MODBUS_SIM", source_address="40105", unit="pf", nominal_value=0.95, noise_sigma=0.005, stale_after_s=15),
    ])

    db.add_all([
        ProductionOrder(id="P2-ORD-101", plant_id="PL-02", line_id="P2-LN-1", order_code="US-OEM-901", customer_name="Midwest Auto OEM (Synthetic)", product_name="Front Fender Panel Set", target_qty=500, completed_qty=210, due_utc=SIM_BASE_UTC + timedelta(hours=5), urgency_tier="Critical", urgency_weight=1.8, revenue_per_hour=1850.0, contribution_margin_per_hour=555.0, margin_basis_reference="Synthetic demo assumption; not a customer financial basis", status="In Progress"),
        ProductionOrder(id="P2-ORD-102", plant_id="PL-02", line_id="P2-LN-2", order_code="US-OEM-902", customer_name="Heartland EV Frames (Synthetic)", product_name="Subframe Weldment", target_qty=300, completed_qty=130, due_utc=SIM_BASE_UTC + timedelta(hours=8), urgency_tier="High", urgency_weight=1.4, revenue_per_hour=1400.0, contribution_margin_per_hour=420.0, margin_basis_reference="Synthetic demo assumption; not a customer financial basis", status="In Progress"),
    ])

    db.add_all([
        MeterBoundary(id="MTR-P2-LN1", plant_id="PL-02", meter_code="EM-P2-LN1", asset_id="P2-LP1-PNL", line_id="P2-LN-1", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Press Line 1 feeder meter"),
        MeterBoundary(id="MTR-P2-LN2", plant_id="PL-02", meter_code="EM-P2-LN2", asset_id="P2-LP2-PNL", line_id="P2-LN-2", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Weld Line 2 feeder meter"),
        MeterBoundary(id="MTR-P2-AC-02", plant_id="PL-02", meter_code="EM-P2-AC-02", asset_id="P2-AC-02", boundary_type="asset_submeter", supports_idle_calc=False, supports_mv=False, notes="Unmetered branch estimate only — does not support verified M&V"),
    ])

    db.add_all([
        TariffSchedule(id="P2-T-OFF", plant_id="PL-02", name="Off-peak", from_hour=22, to_hour=6, rate_per_kwh=0.08),
        TariffSchedule(id="P2-T-STD", plant_id="PL-02", name="Normal", from_hour=6, to_hour=17, rate_per_kwh=0.12),
        TariffSchedule(id="P2-T-PK", plant_id="PL-02", name="Peak", from_hour=17, to_hour=22, rate_per_kwh=0.19),
    ])

    db.add_all([
        LineBaselineSec(plant_id="PL-02", line_id="P2-LN-1", baseline_sec=3.75, target_sec=3.70, history_30d=[], agreement_status="synthetic_demo", baseline_source="synthetic_seed"),
        LineBaselineSec(plant_id="PL-02", line_id="P2-LN-2", baseline_sec=3.95, target_sec=3.90, history_30d=[], agreement_status="synthetic_demo", baseline_source="synthetic_seed"),
    ])

    thresholds = [
        ("correlation_window", "rule", 1800.0, None, "s", "Correlation window"),
        ("dedupe_window", "rule", 300.0, None, "s", "Dedupe window"),
        ("alarm_persistence", "rule", 3.0, None, "s", "Alarm persistence"),
        ("max_plan_revisions", "rule", 2.0, None, "count", "Max plan revisions"),
        ("max_verification_retries", "rule", 2.0, None, "count", "Max verification retries"),
        ("max_overtime_per_week", "workforce", 16.0, None, "h", "Max overtime per week"),
        ("overtime_shift_length", "workforce", 8.0, None, "h", "Overtime shift length"),
        ("workforce_rest_hours", "workforce", 11.0, None, "h", "Workforce rest hours"),
        ("power_factor_limit", "energy", 0.92, None, "ratio", "Power factor limit"),
        ("sec_drift_alert", "energy", 3.0, None, "%", "SEC drift alert"),
        ("sla_ownership_ack", "sla", 300.0, None, "s", "SLA ownership ack"),
        ("sla_supervisor_approval", "sla", 600.0, None, "s", "SLA Supervisor approval"),
        ("sla_manager_approval", "sla", 1800.0, None, "s", "SLA Manager approval"),
        ("sla_execution", "sla", 3600.0, None, "s", "SLA execution"),
        ("utilities_stable_period", "sla", 20.0, None, "s", "Utilities stable period"),
        ("critical_air_pressure", "rule", 5.2, None, "bar", "Critical air pressure"),
        ("min_mv_samples", "energy", 3.0, None, "count", "Minimum valid comparable samples for M&V"),
        ("min_detectable_savings_kwh", "energy", 0.0, None, "kWh", "Minimum detectable positive M&V savings"),
    ]
    for k, cat, vn, vt, u, desc in thresholds:
        db.add(RuleThreshold(plant_id="PL-02", key=k, category=cat, value_num=vn, value_text=vt, unit=u, description=desc))

    db.add_all([
        Shift(id="P2-SH-A", plant_id="PL-02", name="Day Shift", start_hour=6, end_hour=14, label="06:00-14:00"),
        Shift(id="P2-SH-B", plant_id="PL-02", name="Swing Shift", start_hour=14, end_hour=22, label="14:00-22:00"),
        Shift(id="P2-SH-C", plant_id="PL-02", name="Night Shift", start_hour=22, end_hour=6, label="22:00-06:00"),
    ])
    db.flush()

    db.add_all([
        Employee(id="P2-E001", plant_id="PL-02", name="Jordan Miller", role="Compressor Technician", department="Utilities", shift_id="P2-SH-A", ot_week_hours=4.0, hours_since_last_shift=13.0),
        Employee(id="P2-E002", plant_id="PL-02", name="Elena Alvarez", role="Production Line Supervisor", department="Maintenance", shift_id="P2-SH-A", ot_week_hours=6.0, hours_since_last_shift=14.0),
        Employee(id="P2-E003", plant_id="PL-02", name="Chris Taylor", role="Press Operator", department="Production", line_id="P2-LN-1", shift_id="P2-SH-A", ot_week_hours=2.0, hours_since_last_shift=12.0),
        Employee(id="P2-E004", plant_id="PL-02", name="Taylor Morgan", role="Press Operator", department="Production", line_id="P2-LN-2", shift_id="P2-SH-A", ot_week_hours=6.0, hours_since_last_shift=14.0, weekly_off=True),
        Employee(id="P2-E005", plant_id="PL-02", name="Samira Patel", role="Utility Operator", department="Utilities", shift_id="P2-SH-A", ot_week_hours=15.0, hours_since_last_shift=8.0),
    ])
    db.flush()

    db.add_all([
        EmployeeSkill(employee_id="P2-E001", skill_name="Compressor Maintenance", level=4),
        EmployeeSkill(employee_id="P2-E001", skill_name="LOTO", level=3),
        EmployeeSkill(employee_id="P2-E002", skill_name="Compressor Maintenance", level=3),
        EmployeeSkill(employee_id="P2-E002", skill_name="LOTO", level=4),
        EmployeeSkill(employee_id="P2-E003", skill_name="Press Operation", level=3),
        EmployeeSkill(employee_id="P2-E004", skill_name="Press Operation", level=4),
        EmployeeSkill(employee_id="P2-E005", skill_name="Compressor Maintenance", level=3),
        EmployeeSkill(employee_id="P2-E005", skill_name="LOTO", level=3),
    ])
    db.add_all([
        Certification(employee_id="P2-E001", cert_name="LOTO Authorised", skill_name="LOTO", expires_on="2027-08-01", expired=False),
        Certification(employee_id="P2-E002", cert_name="LOTO Authorised", skill_name="LOTO", expires_on="2027-09-01", expired=False),
    ])

    db.add_all([
        AppUser(id="P2-U-SUP", plant_id="PL-02", role="Production Line Supervisor", name="Jordan Miller"),
        AppUser(id="P2-U-WC", plant_id="PL-02", role="Workforce Coordinator", name="Hannah Brooks"),
        AppUser(id="P2-U-PM", plant_id="PL-02", role="Plant Manager", name="Robert Chen"),
    ])
    _seed_role_permissions(db, "PL-02")
    _seed_baseline_readings(db, "PL-02", SIM_BASE_UTC)
    db.add(
        SimulationRun(
            id="SIM-PL-02",
            plant_id="PL-02",
            scenario_key="normal_operation",
            status="idle",
            sim_time_utc=SIM_BASE_UTC,
            step_index=0,
            live_stream_active=False,
            tick_interval_s=2.0,
            log_entries=[{"ts_utc": SIM_BASE_UTC.isoformat(), "message": "Synthetic Plant 02 baseline initialized (USD, America/Chicago)."}],
        )
    )
    db.flush()
    _seed_vendors_absences_attrition(db, "PL-02")


def _seed_europe_plant(db: Session) -> None:
    """Seed a synthetic EUR / Europe-Berlin plant profile for localization and multi-domain demos."""
    if db.get(Plant, "PL-03"):
        return

    plant = Plant(
        id="PL-03",
        name="Rheinwerk Precision Components — Plant 03 (Synthetic)",
        short_name="Plant 03",
        manufacturing_type="Precision Components and Assembly (Synthetic Demo)",
        timezone="Europe/Berlin",
        currency_code="EUR",
        currency_symbol="€",
        unit_system="metric",
        overtime_hourly_rate=35.0,
        config_version=1,
        priority_weights=DEFAULT_RANKING_WEIGHTS,
        is_synthetic=True,
    )
    db.add(plant)
    db.flush()

    db.add_all([
        Zone(id="P3-Z01", plant_id="PL-03", name="Precision Assembly Line", kind="line", gx=0, gy=0, line_id="P3-LN-1"),
        Zone(id="P3-Z02", plant_id="PL-03", name="Compressed Air Plant Room", kind="utility", gx=1, gy=0),
        Zone(id="P3-Z03", plant_id="PL-03", name="Electrical Distribution", kind="utility", gx=2, gy=0),
        Zone(id="P3-Z04", plant_id="PL-03", name="EHS Controlled Work Area", kind="safety", gx=3, gy=0),
    ])
    db.flush()

    db.add(ProductionLine(
        id="P3-LN-1", plant_id="PL-03", short_code="A1", name="Precision Assembly Line A",
        zone_id="P3-Z01", required_crew=5, rated_uph=72.0, base_kw=185.0,
        standby_frac=0.24, uses_compressed_air=True, unit_name="assemblies",
        status="running", output_factor=1.0, current_kw=136.9, units_per_hour_actual=72.0,
    ))
    db.flush()

    db.add_all([
        UtilityAsset(id="P3-AC-01", plant_id="PL-03", name="Plant Compressor P3-AC-01", zone_id="P3-Z02", asset_type="compressor", owner_role="Production Line Supervisor", state="normal"),
        UtilityAsset(id="P3-AC-02", plant_id="PL-03", name="Auxiliary Air Branch P3-AC-02 (Unmetered)", zone_id="P3-Z02", asset_type="compressor", owner_role="Production Line Supervisor", state="normal"),
        UtilityAsset(id="P3-LN1-PNL", plant_id="PL-03", name="Assembly Line A Feeder Panel", zone_id="P3-Z03", asset_type="panel", owner_role="Production Line Supervisor", state="normal"),
    ])
    db.flush()

    db.add(AssetDependency(
        plant_id="PL-03", upstream_asset_id="P3-AC-01", downstream_line_id="P3-LN-1",
        dependency_type="compressed_air_supply", criticality="critical",
    ))
    db.add_all([
        TagMapping(id="S-P3-AC-01-press", plant_id="PL-03", asset_id="P3-AC-01", zone_id="P3-Z02", metric_key="press", source_protocol="OPC_UA_SIM", source_address="ns=3;s=P3.AC01.press", unit="bar", nominal_value=7.2, noise_sigma=0.04, lo_limit=6.0, hi_limit=8.6, warn_lo=6.4, warn_hi=8.2, hysteresis=0.15, rule_code="R1", stale_after_s=15),
        TagMapping(id="S-P3-AC-01-load", plant_id="PL-03", asset_id="P3-AC-01", zone_id="P3-Z02", metric_key="load", source_protocol="OPC_UA_SIM", source_address="ns=3;s=P3.AC01.load", unit="kW", nominal_value=92.0, noise_sigma=2.0, stale_after_s=15),
        TagMapping(id="S-P3-LN1-PNL-load", plant_id="PL-03", asset_id="P3-LN1-PNL", zone_id="P3-Z01", metric_key="load", source_protocol="MODBUS_SIM", source_address="40101", unit="kW", nominal_value=136.0, noise_sigma=3.0, stale_after_s=15),
        TagMapping(id="S-P3-LN1-PNL-pf", plant_id="PL-03", asset_id="P3-LN1-PNL", zone_id="P3-Z01", metric_key="pf", source_protocol="MODBUS_SIM", source_address="40105", unit="pf", nominal_value=0.96, noise_sigma=0.005, stale_after_s=15),
    ])
    db.add_all([
        ProductionOrder(id="P3-ORD-301", plant_id="PL-03", line_id="P3-LN-1", order_code="EU-OEM-301", customer_name="Rhein Mobility Systems (Synthetic)", product_name="Actuator Housing Assembly", target_qty=420, completed_qty=188, due_utc=SIM_BASE_UTC + timedelta(hours=6), urgency_tier="High", urgency_weight=1.5, revenue_per_hour=1450.0, contribution_margin_per_hour=435.0, margin_basis_reference="Synthetic demo assumption; not a customer financial basis", status="In Progress"),
        MeterBoundary(id="MTR-P3-LN1", plant_id="PL-03", meter_code="EM-P3-LN1", asset_id="P3-LN1-PNL", line_id="P3-LN-1", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Assembly Line A feeder meter (synthetic)"),
        MeterBoundary(id="MTR-P3-AC01", plant_id="PL-03", meter_code="EM-P3-AC01", asset_id="P3-AC-01", boundary_type="asset_submeter", supports_idle_calc=True, supports_mv=True, notes="Compressor submeter (synthetic)"),
        MeterBoundary(id="MTR-P3-AC02", plant_id="PL-03", meter_code="EM-P3-AC02", asset_id="P3-AC-02", boundary_type="asset_submeter", supports_idle_calc=False, supports_mv=False, notes="Unmetered branch estimate only"),
        TariffSchedule(id="P3-T-OFF", plant_id="PL-03", name="Off-peak", from_hour=22, to_hour=6, rate_per_kwh=0.08),
        TariffSchedule(id="P3-T-STD", plant_id="PL-03", name="Standard", from_hour=6, to_hour=17, rate_per_kwh=0.12),
        TariffSchedule(id="P3-T-PK", plant_id="PL-03", name="Peak", from_hour=17, to_hour=22, rate_per_kwh=0.19),
        LineBaselineSec(plant_id="PL-03", line_id="P3-LN-1", baseline_sec=5.0, target_sec=4.9, history_30d=[], agreement_status="synthetic_demo", baseline_source="synthetic_seed"),
    ])

    threshold_specs = [
        ("correlation_window", "rule", 1800.0, "s"), ("dedupe_window", "rule", 300.0, "s"),
        ("alarm_persistence", "rule", 3.0, "s"), ("max_plan_revisions", "rule", 2.0, "count"),
        ("max_verification_retries", "rule", 2.0, "count"), ("max_overtime_per_week", "workforce", 16.0, "h"),
        ("overtime_shift_length", "workforce", 8.0, "h"), ("workforce_rest_hours", "workforce", 11.0, "h"),
        ("min_line_coverage_pct", "workforce", 100.0, "%"), ("vendor_buffer_min_slots", "workforce", 2.0, "slots"),
        ("workforce_max_future_skew_s", "workforce", 300.0, "s"), ("power_factor_limit", "energy", 0.92, "ratio"),
        ("sec_drift_alert", "energy", 3.0, "%"), ("sla_ownership_ack", "sla", 300.0, "s"),
        ("sla_supervisor_approval", "sla", 600.0, "s"), ("sla_manager_approval", "sla", 1800.0, "s"),
        ("sla_execution", "sla", 3600.0, "s"), ("utilities_stable_period", "sla", 20.0, "s"),
        ("critical_air_pressure", "rule", 5.2, "bar"), ("min_mv_samples", "energy", 3.0, "count"),
    ]
    db.add_all([
        RuleThreshold(plant_id="PL-03", key=key, category=category, value_num=value, unit=unit, description=key.replace("_", " "))
        for key, category, value, unit in threshold_specs
    ])
    db.add_all([
        Shift(id="P3-SH-A", plant_id="PL-03", name="Early Shift", start_hour=6, end_hour=14, label="06:00-14:00"),
        Shift(id="P3-SH-B", plant_id="PL-03", name="Late Shift", start_hour=14, end_hour=22, label="14:00-22:00"),
        Shift(id="P3-SH-C", plant_id="PL-03", name="Night Shift", start_hour=22, end_hour=6, label="22:00-06:00"),
        Vendor(id="PL03-VND-01", plant_id="PL-03", vendor_code="VND-PL03-01", name="Rheinwerk Technical Services (Synthetic)", specialty="Compressed Air and Electrical Maintenance", contract_headcount_cap=6, hourly_rate=46.0, sla_response_hours=2.0, active=True, is_synthetic=True),
    ])
    db.flush()

    db.add_all([
        Employee(id="P3-E001", plant_id="PL-03", name="Marta Fischer", role="Compressor Technician", department="Utilities", shift_id="P3-SH-A", ot_week_hours=3.0, hours_since_last_shift=13.0, employment_type="direct", is_synthetic=True),
        Employee(id="P3-E002", plant_id="PL-03", name="Jonas Weber", role="Assembly Operator", department="Production", line_id="P3-LN-1", shift_id="P3-SH-A", ot_week_hours=2.0, hours_since_last_shift=12.0, employment_type="direct", is_synthetic=True),
        Employee(id="P3-E003", plant_id="PL-03", name="Leonie Bauer", role="Maintenance Technician", department="Maintenance", shift_id="P3-SH-A", ot_week_hours=4.0, hours_since_last_shift=14.0, employment_type="contractor", vendor_id="PL03-VND-01", is_synthetic=True),
        Employee(id="P3-E004", plant_id="PL-03", name="Noah Klein", role="Assembly Operator", department="Production", line_id="P3-LN-1", shift_id="P3-SH-B", ot_week_hours=1.0, hours_since_last_shift=12.0, employment_type="direct", is_synthetic=True),
    ])
    db.flush()
    db.add_all([
        EmployeeSkill(employee_id="P3-E001", skill_name="Compressor Maintenance", level=4),
        EmployeeSkill(employee_id="P3-E001", skill_name="LOTO", level=3),
        EmployeeSkill(employee_id="P3-E002", skill_name="Assembly Operation", level=4),
        EmployeeSkill(employee_id="P3-E003", skill_name="Electrical Diagnostics", level=4),
        EmployeeSkill(employee_id="P3-E003", skill_name="LOTO", level=4),
        EmployeeSkill(employee_id="P3-E004", skill_name="Assembly Operation", level=3),
        Certification(employee_id="P3-E001", cert_name="LOTO Authorised", skill_name="LOTO", expires_on="2027-12-31", expired=False),
        Certification(employee_id="P3-E003", cert_name="Electrical Safety and LOTO", skill_name="LOTO", expires_on="2027-11-30", expired=False),
    ])
    db.add_all([
        AppUser(id="P3-U-SUP", plant_id="PL-03", role="Production Line Supervisor", name="Jonas Weber"),
        AppUser(id="P3-U-WC", plant_id="PL-03", role="Workforce Coordinator", name="Lukas Hoffmann"),
        AppUser(id="P3-U-PM", plant_id="PL-03", role="Plant Manager", name="Eva Schmidt"),
    ])
    _seed_role_permissions(db, "PL-03")
    _seed_baseline_readings(db, "PL-03", SIM_BASE_UTC)
    db.add(SimulationRun(
        id="SIM-PL-03", plant_id="PL-03", scenario_key="normal_operation", status="idle",
        sim_time_utc=SIM_BASE_UTC, step_index=0, live_stream_active=False, tick_interval_s=2.0,
        log_entries=[{"ts_utc": SIM_BASE_UTC.isoformat(), "message": "Synthetic Plant 03 baseline initialized (EUR, Europe/Berlin)."}],
    ))
    db.flush()


def _seed_vendors_absences_attrition(db: Session, plant_id: str) -> None:
    """Idempotently seed 5 synthetic vendors, contractor affiliations, absences, and attrition history."""
    if plant_id == "PL-01":
        vendors_spec = [
            ("PL01-VND-01", "VND-PL01-01", "Precision Pneumatics & Air Systems (Synthetic)", "Compressed Air & Utility Maintenance", 15, 480.0, 2.0),
            ("PL01-VND-02", "VND-PL01-02", "Apex CNC Millwright Services (Synthetic)", "CNC Spindle & Line Maintenance", 18, 440.0, 2.5),
            ("PL01-VND-03", "VND-PL01-03", "Shakti Industrial Staffing Partners (Synthetic)", "Production Line Operators", 25, 310.0, 3.0),
            ("PL01-VND-04", "VND-PL01-04", "VoltGuard Electrical & LOTO Contractors (Synthetic)", "High-Voltage & LOTO Electrical", 12, 520.0, 1.5),
            ("PL01-VND-05", "VND-PL01-05", "SafeLine QA & EHS Field Support (Synthetic)", "Quality Inspection & EHS Support", 10, 360.0, 4.0),
        ]
    elif plant_id == "PL-02":
        vendors_spec = [
            ("PL02-VND-01", "VND-PL02-01", "Midwest Compressed Air Solutions (Synthetic)", "Compressed Air & Utility Maintenance", 10, 56.0, 2.0),
            ("PL02-VND-02", "VND-PL02-02", "GreatLakes Stamping Press Techs (Synthetic)", "Stamping Press & Die Maintenance", 14, 52.0, 2.5),
            ("PL02-VND-03", "VND-PL02-03", "Heartland Manufacturing Temp Staffing (Synthetic)", "Press & Assembly Operators", 20, 34.0, 3.5),
            ("PL02-VND-04", "VND-PL02-04", "ArcSafe Industrial Electrical (Synthetic)", "Electrical & LOTO Compliance", 8, 62.0, 1.5),
            ("PL02-VND-05", "VND-PL02-05", "Lakeview Metrology & Safety (Synthetic)", "Quality Inspection & EHS Support", 8, 42.0, 4.0),
        ]
    else:
        return

    vendor_map: dict[str, Vendor] = {}
    plant_obj = db.get(Plant, plant_id)
    if plant_obj and plant_obj.is_synthetic:
        plant_obj.workforce_demographics_approved = True

    # Ensure configurable workforce staffing-risk thresholds exist for every plant
    for t_key, t_val, t_unit, t_desc in [
        ("min_line_coverage_pct", 100.0, "%", "Minimum required line crew coverage before opening a workforce staffing case"),
        ("vendor_buffer_min_slots", 2.0, "slots", "Minimum remaining vendor contract capacity buffer before raising a staffing risk case"),
        ("workforce_max_future_skew_s", 300.0, "s", "Maximum allowed future clock skew for inbound HRMS/VMS workforce events"),
    ]:
        exists_t = db.scalar(
            select(RuleThreshold.id).where(RuleThreshold.plant_id == plant_id, RuleThreshold.key == t_key)
        )
        if not exists_t:
            db.add(RuleThreshold(plant_id=plant_id, key=t_key, category="workforce", value_num=t_val, unit=t_unit, description=t_desc))
    for vid, code, name, spec, cap, rate, sla in vendors_spec:
        existing_v = db.get(Vendor, vid)
        if not existing_v:
            existing_v = Vendor(
                id=vid,
                plant_id=plant_id,
                vendor_code=code,
                name=name,
                specialty=spec,
                contract_headcount_cap=cap,
                hourly_rate=rate,
                sla_response_hours=sla,
                active=True,
                is_synthetic=True,
            )
            db.add(existing_v)
        vendor_map[vid] = existing_v
    db.flush()

    if plant_id == "PL-01":
        # Affiliate ~34 deterministic employees as synthetic contractors across the 5 vendors
        # while keeping core demo direct technicians (E005, E006, E007, E012, E041) as direct staff.
        protected_direct = {"E005", "E006", "E007", "E012", "E041"}
        active_emps = db.scalars(
            select(Employee).where(Employee.plant_id == "PL-01", Employee.is_active.is_(True)).order_by(Employee.id)
        ).all()
        already_affiliated = any(e.vendor_id is not None for e in active_emps)
        vendor_ids = [v[0] for v in vendors_spec]
        for idx, emp in enumerate(active_emps):
            if emp.hire_date is None:
                emp.hire_date = date(2022 + (idx % 4), 1 + (idx % 12), 1 + (idx % 24))
            if emp.gender is None:
                emp.gender = "unknown" if (idx % 17 == 0) else ("female" if (idx % 4 == 2) else "male")
            if not already_affiliated and emp.id not in protected_direct and (idx % 4 == 1):
                emp.employment_type = "contractor"
                emp.vendor_id = vendor_ids[(idx // 4) % len(vendor_ids)]
            elif not emp.employment_type:
                emp.employment_type = "direct"

        # Seed inactive separated employees referenced by historical attrition records
        pl01_sep_specs = [
            ("PL01-SEP-01", "Arjun Mehta (Separated)", "Utility Technician", "Utilities", "LN-1", "SH-A", "direct", None, date(2023, 3, 15), datetime(2025, 11, 18, 10, 0, tzinfo=timezone.utc), "voluntary_resignation", True, "Relocated to another city (synthetic record)"),
            ("PL01-SEP-02", "Kiran Verma (Separated)", "CNC Operator", "Production", "LN-2", "SH-B", "contractor", "PL01-VND-03", date(2025, 1, 10), datetime(2026, 3, 28, 12, 0, tzinfo=timezone.utc), "contract_end", True, "Fixed-term contractor rotation completed (synthetic)"),
            ("PL01-SEP-03", "Suresh Yadav (Separated)", "Mechanical Technician", "Maintenance", "LN-1", "SH-A", "contractor", "PL01-VND-02", date(2024, 6, 1), datetime(2026, 6, 15, 9, 30, tzinfo=timezone.utc), "voluntary_resignation", True, "Accepted external maintenance lead role (synthetic)"),
            ("PL01-SEP-04", "Deepak Joshi (Separated)", "CNC Operator", "Production", "LN-3", "SH-C", "direct", None, date(2021, 9, 5), datetime(2026, 8, 22, 11, 0, tzinfo=timezone.utc), "voluntary_resignation", True, "Night-shift attrition (synthetic)"),
            ("PL01-SEP-05", "Nikhil Rao (Separated)", "Electrical Technician", "Maintenance", "LN-2", "SH-B", "contractor", "PL01-VND-04", date(2025, 4, 12), datetime(2026, 10, 14, 8, 45, tzinfo=timezone.utc), "involuntary_termination", False, "Attendance policy separation (synthetic)"),
            ("PL01-SEP-06", "Ramesh Kulkarni (Separated)", "Senior Millwright", "Maintenance", None, "SH-A", "direct", None, date(2016, 2, 1), datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc), "retirement", True, "Planned retirement after handover (synthetic)"),
            ("PL01-SEP-07", "Vikas Tiwari (Separated)", "QA Inspector", "Quality", "LN-4", "SH-B", "contractor", "PL01-VND-05", date(2025, 8, 1), datetime(2026, 11, 24, 10, 15, tzinfo=timezone.utc), "contract_end", True, "Vendor assignment concluded (synthetic)"),
            ("PL01-SEP-08", "Harish Gowda (Separated)", "Compressor Technician", "Utilities", "LN-1", "SH-C", "contractor", "PL01-VND-01", date(2025, 5, 19), datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc), "voluntary_resignation", True, "Recent Shift-C utilities departure creating coverage pressure (synthetic)"),
        ]
        for sep_eid, ename, role, dept, opt_lid, shid, etype, opt_vid, hdate, sep_utc, cat, vol, notes in pl01_sep_specs:
            if not db.get(Employee, sep_eid):
                db.add(Employee(
                    id=sep_eid, plant_id="PL-01", name=ename, role=role, department=dept,
                    line_id=opt_lid, shift_id=shid, employment_type=etype, vendor_id=opt_vid,
                    hire_date=hdate, is_active=False, ot_week_hours=0.0, hours_since_last_shift=48.0,
                    is_synthetic=True,
                ))
            idem = f"seed:PL-01:attr:{sep_eid}"
            exists = db.scalar(select(WorkforceAttritionRecord.id).where(WorkforceAttritionRecord.plant_id == "PL-01", WorkforceAttritionRecord.idempotency_key == idem))
            if not exists:
                db.add(WorkforceAttritionRecord(
                    id=str(uuid.uuid5(uuid.NAMESPACE_DNS, idem)),
                    plant_id="PL-01",
                    employee_id=sep_eid,
                    employee_name=ename,
                    role=role,
                    department=dept,
                    line_id=opt_lid,
                    shift_id=shid,
                    employment_type=etype,
                    vendor_id=opt_vid,
                    vendor_name=vendor_map[opt_vid].name if opt_vid and opt_vid in vendor_map else None,
                    separation_date_utc=sep_utc,
                    category=cat,
                    voluntary=vol,
                    notes=notes,
                    source_system="synthetic_seed",
                    idempotency_key=idem,
                    is_synthetic=True,
                ))
        db.flush()

        # Dated absence history across Jul-Dec 2026
        abs_pool = [e for e in active_emps]
        if abs_pool:
            abs_specs = [
                (0, "SH-A", "LN-1", datetime(2026, 7, 8, 4, 30, tzinfo=timezone.utc), "annual_leave", True, "Scheduled summer leave (synthetic)"),
                (4, "SH-B", "LN-2", datetime(2026, 7, 19, 10, 0, tzinfo=timezone.utc), "sick_leave", False, "Seasonal fever absence (synthetic)"),
                (9, "SH-C", "LN-3", datetime(2026, 8, 3, 18, 0, tzinfo=timezone.utc), "no_show", False, "Unreported Shift-C absence (synthetic)"),
                (13, "SH-A", "LN-2", datetime(2026, 8, 21, 5, 0, tzinfo=timezone.utc), "annual_leave", True, "Planned family leave (synthetic)"),
                (17, "SH-B", "LN-4", datetime(2026, 9, 10, 9, 30, tzinfo=timezone.utc), "sick_leave", False, "Medical rest day (synthetic)"),
                (21, "SH-A", "LN-1", datetime(2026, 9, 25, 4, 0, tzinfo=timezone.utc), "emergency_leave", False, "Family emergency call-off (synthetic)"),
                (25, "SH-C", "LN-2", datetime(2026, 10, 6, 17, 30, tzinfo=timezone.utc), "sick_leave", False, "Back strain medical leave (synthetic)"),
                (29, "SH-B", "LN-1", datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc), "annual_leave", True, "Approved festival leave (synthetic)"),
                (33, "SH-A", "LN-3", datetime(2026, 10, 29, 4, 15, tzinfo=timezone.utc), "annual_leave", True, "Approved personal PTO (synthetic)"),
                (37, "SH-C", "LN-1", datetime(2026, 11, 5, 18, 15, tzinfo=timezone.utc), "no_show", False, "Unscheduled Shift-C absence (synthetic)"),
                (41, "SH-B", "LN-2", datetime(2026, 11, 14, 9, 45, tzinfo=timezone.utc), "sick_leave", False, "Viral flu sick call (synthetic)"),
                (45, "SH-A", "LN-4", datetime(2026, 11, 21, 4, 30, tzinfo=timezone.utc), "annual_leave", True, "Planned leave (synthetic)"),
                (49, "SH-C", "LN-3", datetime(2026, 11, 28, 17, 45, tzinfo=timezone.utc), "emergency_leave", False, "Urgent home repair call-off (synthetic)"),
                (53, "SH-B", "LN-1", datetime(2026, 12, 2, 9, 15, tzinfo=timezone.utc), "sick_leave", False, "Short-notice sick call (synthetic)"),
                (57, "SH-A", "LN-2", datetime(2026, 12, 5, 4, 20, tzinfo=timezone.utc), "annual_leave", True, "Pre-approved PTO (synthetic)"),
                (61, "SH-C", "LN-1", datetime(2026, 12, 7, 17, 30, tzinfo=timezone.utc), "sick_leave", False, "Recent unplanned Shift-C absence (synthetic)"),
                (65, "SH-B", "LN-2", datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc), "emergency_leave", False, "Recent Shift-B unplanned absence (synthetic)"),
                (69, "SH-A", "LN-1", datetime(2026, 12, 9, 3, 45, tzinfo=timezone.utc), "sick_leave", False, "Current shift unplanned sick call (synthetic)"),
            ]
            # Prefer specific contractor & direct mix by picking offset slots cleanly
            contractors = [e for e in abs_pool if e.employment_type == "contractor"]
            directs = [e for e in abs_pool if e.employment_type == "direct"]
            for i, (offset, sh_id, ln_id, dt_utc, cat, planned, reason) in enumerate(abs_specs):
                src_list = contractors if (contractors and i % 3 == 0) else (directs or abs_pool)
                emp = src_list[(offset + i) % len(src_list)]
                idem = f"seed:PL-01:abs:{i:03d}"
                exists = db.scalar(select(WorkforceAbsenceRecord.id).where(WorkforceAbsenceRecord.plant_id == "PL-01", WorkforceAbsenceRecord.idempotency_key == idem))
                if not exists:
                    db.add(WorkforceAbsenceRecord(
                        id=str(uuid.uuid5(uuid.NAMESPACE_DNS, idem)),
                        plant_id="PL-01",
                        employee_id=emp.id,
                        vendor_id=emp.vendor_id,
                        shift_id=emp.shift_id or sh_id,
                        line_id=emp.line_id or ln_id,
                        employment_type=emp.employment_type or "direct",
                        absence_date_utc=dt_utc,
                        category=cat,
                        planned=planned,
                        reason=reason,
                        source_system="synthetic_seed",
                        idempotency_key=idem,
                        is_synthetic=True,
                    ))

    elif plant_id == "PL-02":
        # Expand PL-02 with synthetic contractor & direct operators/technicians across P2-SH-A/B/C
        extra_p2_emps = [
            ("P2-E006", "Marcus Vance", "Press Technician", "Maintenance", "P2-LN-1", "P2-SH-A", "contractor", "PL02-VND-02", date(2024, 4, 10), [("Mechanical Maintenance", 4), ("Press Maintenance", 4)], True),
            ("P2-E007", "Hannah Brooks", "Compressor Tech", "Utilities", "P2-LN-1", "P2-SH-A", "contractor", "PL02-VND-01", date(2024, 8, 15), [("Compressor Maintenance", 4), ("LOTO", 4)], True),
            ("P2-E008", "Carlos Mendez", "Press Operator", "Production", "P2-LN-2", "P2-SH-B", "contractor", "PL02-VND-03", date(2025, 2, 1), [("Press Operation", 3)], False),
            ("P2-E009", "Rachel Kim", "Electrical Technician", "Maintenance", "P2-LN-2", "P2-SH-B", "contractor", "PL02-VND-04", date(2024, 11, 20), [("Electrical Diagnostics", 4), ("LOTO", 4)], True),
            ("P2-E010", "Devon Carter", "QA & EHS Specialist", "Quality", "P2-LN-1", "P2-SH-B", "contractor", "PL02-VND-05", date(2025, 5, 5), [("Quality Inspection", 4)], False),
            ("P2-E011", "Priya Nair", "Press Operator", "Production", "P2-LN-1", "P2-SH-B", "direct", None, date(2022, 6, 12), [("Press Operation", 4)], False),
            ("P2-E012", "Owen Gallagher", "Utility Technician", "Utilities", None, "P2-SH-C", "contractor", "PL02-VND-01", date(2025, 3, 18), [("Compressor Maintenance", 3), ("LOTO", 3)], True),
            ("P2-E013", "Brianna Scott", "Press Operator", "Production", "P2-LN-2", "P2-SH-C", "contractor", "PL02-VND-03", date(2025, 7, 7), [("Press Operation", 3)], False),
            ("P2-E014", "Lucas Bennett", "Millwright", "Maintenance", "P2-LN-2", "P2-SH-C", "direct", None, date(2021, 10, 3), [("Mechanical Maintenance", 4), ("LOTO", 4)], True),
            ("P2-E015", "Sofia Rossi", "Press Operator", "Production", "P2-LN-1", "P2-SH-C", "contractor", "PL02-VND-03", date(2025, 9, 9), [("Press Operation", 3)], False),
        ]
        for p2_eid, ename, role, dept, p2_lid, shid, etype, p2_vid, hdate, skills, add_loto in extra_p2_emps:
            if not db.get(Employee, p2_eid):
                db.add(Employee(
                    id=p2_eid, plant_id="PL-02", name=ename, role=role, department=dept,
                    line_id=p2_lid, shift_id=shid, employment_type=etype, vendor_id=p2_vid,
                    hire_date=hdate, is_active=True, ot_week_hours=4.0, hours_since_last_shift=12.0,
                    is_synthetic=True,
                ))
                db.flush()
                for sname, lvl in skills:
                    db.add(EmployeeSkill(employee_id=p2_eid, skill_name=sname, level=lvl))
                if add_loto:
                    db.add(Certification(employee_id=p2_eid, cert_name="NFPA 70E / LOTO Qualified", skill_name="LOTO", expires_on="2027-06-30", expired=False))

        # Backfill hire_date and optional synthetic aggregate gender on PL-02 employees
        p2_active = db.scalars(
            select(Employee).where(Employee.plant_id == "PL-02", Employee.is_active.is_(True)).order_by(Employee.id)
        ).all()
        for idx, emp in enumerate(p2_active):
            if emp.hire_date is None:
                emp.hire_date = date(2022 + (idx % 3), 2 + (idx % 9), 5 + idx)
            if emp.gender is None:
                emp.gender = "unknown" if (idx % 13 == 0) else ("female" if (idx % 3 == 1) else "male")

        pl02_sep_specs = [
            ("PL02-SEP-01", "Kyle Henderson (Separated)", "Press Operator", "Production", "P2-LN-1", "P2-SH-B", "contractor", "PL02-VND-03", date(2024, 5, 1), datetime(2025, 12, 10, 15, 0, tzinfo=timezone.utc), "contract_end", True, "Seasonal temp contract concluded (synthetic)"),
            ("PL02-SEP-02", "Nora Alvarez (Separated)", "Press Technician", "Maintenance", "P2-LN-2", "P2-SH-A", "direct", None, date(2021, 3, 14), datetime(2026, 5, 19, 16, 0, tzinfo=timezone.utc), "voluntary_resignation", True, "Relocated (synthetic)"),
            ("PL02-SEP-03", "Trevor Cole (Separated)", "Electrical Contractor", "Maintenance", "P2-LN-2", "P2-SH-C", "contractor", "PL02-VND-04", date(2025, 1, 20), datetime(2026, 9, 8, 14, 0, tzinfo=timezone.utc), "voluntary_resignation", True, "Contractor reassigned by vendor (synthetic)"),
            ("PL02-SEP-04", "Mia Foster (Separated)", "QA Specialist", "Quality", "P2-LN-1", "P2-SH-B", "contractor", "PL02-VND-05", date(2025, 6, 1), datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc), "contract_end", True, "Vendor rotation ended (synthetic)"),
        ]
        for sep2_eid, ename, role, dept, opt_lid2, shid, etype, opt_vid2, hdate, sep_utc, cat, vol, notes in pl02_sep_specs:
            if not db.get(Employee, sep2_eid):
                db.add(Employee(
                    id=sep2_eid, plant_id="PL-02", name=ename, role=role, department=dept,
                    line_id=opt_lid2, shift_id=shid, employment_type=etype, vendor_id=opt_vid2,
                    hire_date=hdate, is_active=False, ot_week_hours=0.0, hours_since_last_shift=48.0,
                    is_synthetic=True,
                ))
            idem = f"seed:PL-02:attr:{sep2_eid}"
            exists = db.scalar(select(WorkforceAttritionRecord.id).where(WorkforceAttritionRecord.plant_id == "PL-02", WorkforceAttritionRecord.idempotency_key == idem))
            if not exists:
                db.add(WorkforceAttritionRecord(
                    id=str(uuid.uuid5(uuid.NAMESPACE_DNS, idem)),
                    plant_id="PL-02",
                    employee_id=sep2_eid,
                    employee_name=ename,
                    role=role,
                    department=dept,
                    line_id=opt_lid2,
                    shift_id=shid,
                    employment_type=etype,
                    vendor_id=opt_vid2,
                    vendor_name=vendor_map[opt_vid2].name if opt_vid2 and opt_vid2 in vendor_map else None,
                    separation_date_utc=sep_utc,
                    category=cat,
                    voluntary=vol,
                    notes=notes,
                    source_system="synthetic_seed",
                    idempotency_key=idem,
                    is_synthetic=True,
                ))
        db.flush()

        p2_abs_specs = [
            ("P2-E001", "P2-SH-A", "P2-LN-1", datetime(2026, 8, 14, 14, 0, tzinfo=timezone.utc), "annual_leave", True, "Planned summer PTO (synthetic)"),
            ("P2-E008", "P2-SH-B", "P2-LN-2", datetime(2026, 9, 22, 19, 30, tzinfo=timezone.utc), "sick_leave", False, "Sick call (synthetic)"),
            ("P2-E012", "P2-SH-C", None, datetime(2026, 10, 15, 4, 30, tzinfo=timezone.utc), "no_show", False, "Night shift no-show (synthetic)"),
            ("P2-E006", "P2-SH-A", "P2-LN-1", datetime(2026, 11, 11, 13, 0, tzinfo=timezone.utc), "annual_leave", True, "Approved PTO (synthetic)"),
            ("P2-E013", "P2-SH-C", "P2-LN-2", datetime(2026, 11, 29, 4, 0, tzinfo=timezone.utc), "emergency_leave", False, "Family emergency (synthetic)"),
            ("P2-E009", "P2-SH-B", "P2-LN-2", datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc), "sick_leave", False, "Medical absence (synthetic)"),
            ("P2-E010", "P2-SH-B", "P2-LN-1", datetime(2026, 12, 8, 19, 30, tzinfo=timezone.utc), "sick_leave", False, "Recent QA contractor sick call (synthetic)"),
            ("P2-E007", "P2-SH-A", "P2-LN-1", datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc), "emergency_leave", False, "Current morning contractor call-off (synthetic)"),
        ]
        for i, (abs_eid, sh_id, opt_ln_id, dt_utc, cat, planned, reason) in enumerate(p2_abs_specs):
            abs_emp = db.get(Employee, abs_eid)
            if not abs_emp:
                continue
            idem = f"seed:PL-02:abs:{i:03d}"
            exists = db.scalar(select(WorkforceAbsenceRecord.id).where(WorkforceAbsenceRecord.plant_id == "PL-02", WorkforceAbsenceRecord.idempotency_key == idem))
            if not exists:
                db.add(WorkforceAbsenceRecord(
                    id=str(uuid.uuid5(uuid.NAMESPACE_DNS, idem)),
                    plant_id="PL-02",
                    employee_id=abs_emp.id,
                    vendor_id=abs_emp.vendor_id,
                    shift_id=abs_emp.shift_id or sh_id,
                    line_id=abs_emp.line_id or opt_ln_id,
                    employment_type=abs_emp.employment_type or "direct",
                    absence_date_utc=dt_utc,
                    category=cat,
                    planned=planned,
                    reason=reason,
                    source_system="synthetic_seed",
                    idempotency_key=idem,
                    is_synthetic=True,
                ))


def seed_plant_data(db: Session) -> dict[str, int]:
    """Idempotently seed Plant 01 (and Plant 02 multi-manufacturer profile) synthetic master data."""
    if db.scalar(select(Plant.id).where(Plant.id == "PL-01")):
        # Ensure SIM-PL-01 and PL-02 exist if upgrading from 0001
        plant_01 = db.get(Plant, "PL-01")
        if plant_01 and plant_01.is_synthetic and not db.get(SimulationRun, "SIM-PL-01"):
            old_sim = db.get(SimulationRun, "SIM-CURRENT")
            if old_sim and old_sim.plant_id != "PL-01":
                old_sim = None
            db.add(
                SimulationRun(
                    id="SIM-PL-01",
                    plant_id="PL-01",
                    scenario_key=old_sim.scenario_key if old_sim else "normal_operation",
                    status=old_sim.status if old_sim else "idle",
                    sim_time_utc=old_sim.sim_time_utc if old_sim else SIM_BASE_UTC,
                    step_index=old_sim.step_index if old_sim else 0,
                    log_entries=old_sim.log_entries if old_sim else [],
                )
            )
        _seed_vendors_absences_attrition(db, "PL-01")
        _seed_action_policies(db, "PL-01")
        _seed_second_plant(db)
        _seed_europe_plant(db)
        _seed_action_policies(db, "PL-02")
        _seed_action_policies(db, "PL-03")
        db.commit()
        return {"already_seeded": 1}

    with SEED_FILE.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    plant_rows = _parse_sheet(raw["Plant"])
    p0 = plant_rows[0]
    plant = Plant(
        id=p0["id"],
        name=p0["name"],
        short_name=p0["short"],
        manufacturing_type="Precision Discrete Manufacturing (Synthetic Demo)",
        timezone="Asia/Kolkata",
        currency_code="INR",
        currency_symbol="₹",
        unit_system="metric",
        overtime_hourly_rate=380.0,
        config_version=1,
        priority_weights=DEFAULT_RANKING_WEIGHTS,
        workforce_demographics_approved=True,
        is_synthetic=True,
    )
    db.add(plant)
    db.flush()

    zones_rows = _parse_sheet(raw["Zones"])
    lines_rows = _parse_sheet(raw["Lines"])
    zone_to_line = {r["zone"]: r["id"] for r in lines_rows}
    for z in zones_rows:
        db.add(
            Zone(
                id=z["id"],
                plant_id=plant.id,
                name=z["name"],
                kind=z["kind"],
                gx=_as_int(z.get("gx")),
                gy=_as_int(z.get("gy")),
                line_id=zone_to_line.get(z["id"]),
            )
        )
    db.flush()

    for line_row in lines_rows:
        db.add(
            ProductionLine(
                id=line_row["id"],
                plant_id=plant.id,
                short_code=line_row["short"],
                name=line_row["name"],
                zone_id=line_row["zone"],
                required_crew=_as_int(line_row.get("required"), 4),
                rated_uph=float(line_row["rate"]),
                base_kw=float(line_row["baseKw"]),
                standby_frac=float(line_row["standbyFrac"]),
                uses_compressed_air=_as_bool(line_row.get("air")),
                unit_name=line_row.get("unit") or "units",
                status="running",
                output_factor=1.0,
                current_kw=round(float(line_row["baseKw"]) * 0.74, 2),
                units_per_hour_actual=float(line_row["rate"]),
            )
        )
    db.flush()

    asset_rows = _parse_sheet(raw["Utility_Assets"])
    asset_ids = {a["id"] for a in asset_rows}
    line_ids = {line_row["id"] for line_row in lines_rows}
    for a in asset_rows:
        db.add(
            UtilityAsset(
                id=a["id"],
                plant_id=plant.id,
                name=a["name"],
                zone_id=a["zone"],
                asset_type=a["type"],
                rated_kw=_as_float(a.get("ratedKw"), 0.0) or 0.0,
                owner_role="Production Line Supervisor",
                state="normal",
                config_version=1,
            )
        )
    db.flush()

    for a in asset_rows:
        feeds_str = a.get("feeds") or ""
        for target in [x.strip() for x in feeds_str.split(";") if x.strip()]:
            if target in line_ids:
                db.add(
                    AssetDependency(
                        plant_id=plant.id,
                        upstream_asset_id=a["id"],
                        downstream_line_id=target,
                        dependency_type="compressed_air_supply" if a["type"] in {"compressor", "dryer", "receiver"} else "utility_supply",
                        criticality="critical" if a["id"] in {"AC-01", "AC-02", "EL-01", "EL-02"} else "high",
                    )
                )
            elif target in asset_ids:
                db.add(
                    AssetDependency(
                        plant_id=plant.id,
                        upstream_asset_id=a["id"],
                        downstream_asset_id=target,
                        dependency_type="utility_feed",
                        criticality="high",
                    )
                )
    db.flush()

    sensor_rows = _parse_sheet(raw["Sensors"])
    for s in sensor_rows:
        db.add(
            TagMapping(
                id=s["id"],
                plant_id=plant.id,
                asset_id=s["asset"],
                zone_id=s["zone"],
                metric_key=s["key"],
                source_protocol="OPC_UA_SIM",
                source_address=f"ns=2;s={s['asset']}.{s['key']}",
                unit=s.get("unit") or "",
                scale_factor=1.0,
                nominal_value=float(s["nom"]),
                noise_sigma=_as_float(s.get("noise"), 0.05) or 0.0,
                lo_limit=_as_float(s.get("lo")),
                hi_limit=_as_float(s.get("hi")),
                warn_lo=_as_float(s.get("warnLo")),
                warn_hi=_as_float(s.get("warnHi")),
                hysteresis=0.15 if s.get("rule") == "R1" else 0.1,
                rule_code=s.get("rule") or None,
                stale_after_s=15,
                config_version=1,
            )
        )
    db.flush()

    orders = [
        ProductionOrder(
            id="ORD-2026-401",
            plant_id=plant.id,
            line_id="LN-A",
            order_code="PO-AUTO-881",
            customer_name="Bharat DriveTrain Systems (Synthetic)",
            product_name="Precision CNC Housing Batch A",
            target_qty=320,
            completed_qty=140,
            due_utc=SIM_BASE_UTC + timedelta(hours=6),
            urgency_tier="Critical",
            urgency_weight=1.8,
            revenue_per_hour=42000.0,
            contribution_margin_per_hour=12600.0,
            margin_basis_reference="Synthetic demo assumption; not a customer financial basis",
            status="In Progress",
        ),
        ProductionOrder(
            id="ORD-2026-402",
            plant_id=plant.id,
            line_id="LN-B",
            order_code="PO-IND-882",
            customer_name="Southern Motion Controls (Synthetic)",
            product_name="Electro-Pneumatic Valve Assembly",
            target_qty=480,
            completed_qty=210,
            due_utc=SIM_BASE_UTC + timedelta(hours=8),
            urgency_tier="High",
            urgency_weight=1.4,
            revenue_per_hour=31000.0,
            contribution_margin_per_hour=9300.0,
            margin_basis_reference="Synthetic demo assumption; not a customer financial basis",
            status="In Progress",
        ),
        ProductionOrder(
            id="ORD-2026-403",
            plant_id=plant.id,
            line_id="LN-C",
            order_code="PO-EXP-883",
            customer_name="Deccan Export Logistics (Synthetic)",
            product_name="Export Cartonized Actuator Kit",
            target_qty=900,
            completed_qty=400,
            due_utc=SIM_BASE_UTC + timedelta(hours=12),
            urgency_tier="Standard",
            urgency_weight=1.1,
            revenue_per_hour=22000.0,
            contribution_margin_per_hour=6600.0,
            margin_basis_reference="Synthetic demo assumption; not a customer financial basis",
            status="In Progress",
        ),
        ProductionOrder(
            id="ORD-2026-404",
            plant_id=plant.id,
            line_id="LN-D",
            order_code="PO-QC-884",
            customer_name="Internal QA Gate (Synthetic)",
            product_name="CMM Dimensional Sign-off",
            target_qty=400,
            completed_qty=190,
            due_utc=SIM_BASE_UTC + timedelta(hours=10),
            urgency_tier="Standard",
            urgency_weight=1.0,
            revenue_per_hour=12000.0,
            contribution_margin_per_hour=3600.0,
            margin_basis_reference="Synthetic demo assumption; not a customer financial basis",
            status="In Progress",
        ),
    ]
    db.add_all(orders)

    boundaries = [
        MeterBoundary(id="MTR-MAIN", plant_id=plant.id, meter_code="EM-EL-01", asset_id="EL-01", boundary_type="main_feeder", supports_idle_calc=True, supports_mv=True, notes="Main 1.6 MVA incomer meter"),
        MeterBoundary(id="MTR-LN-A", plant_id=plant.id, meter_code="EM-LA-PNL", asset_id="LA-PNL", line_id="LN-A", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Line A dedicated feeder meter"),
        MeterBoundary(id="MTR-LN-B", plant_id=plant.id, meter_code="EM-LB-PNL", asset_id="LB-PNL", line_id="LN-B", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Line B dedicated feeder meter"),
        MeterBoundary(id="MTR-LN-C", plant_id=plant.id, meter_code="EM-LC-PNL", asset_id="LC-PNL", line_id="LN-C", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Line C dedicated feeder meter"),
        MeterBoundary(id="MTR-LN-D", plant_id=plant.id, meter_code="EM-LD-PNL", asset_id="LD-PNL", line_id="LN-D", boundary_type="line_feeder", supports_idle_calc=True, supports_mv=True, notes="Line D dedicated feeder meter"),
        MeterBoundary(id="MTR-AC-01", plant_id=plant.id, meter_code="EM-AC-01", asset_id="AC-01", boundary_type="asset_submeter", supports_idle_calc=True, supports_mv=True, notes="Compressor AC-01 power submeter"),
        MeterBoundary(id="MTR-AC-02", plant_id=plant.id, meter_code="EM-AC-02", asset_id="AC-02", boundary_type="asset_submeter", supports_idle_calc=False, supports_mv=False, notes="AC-02 unmetered branch estimate only — does not support verified M&V"),
    ]
    db.add_all(boundaries)

    thr_rows = _parse_sheet(raw["Config_Thresholds"])
    for r in thr_rows:
        setting = r["setting"]
        key = setting.lower().replace(" ", "_").replace("/", "_").replace("-", "_")
        val = r.get("value")
        val_num = None
        val_text = None
        if val is not None:
            try:
                val_num = float(val)
            except (TypeError, ValueError):
                val_text = str(val)
        else:
            val_text = ""
        cat = "sla" if "sla" in key or "period" in key else "energy" if any(k in key for k in ("power", "sec")) else "workforce" if any(k in key for k in ("overtime", "rest")) else "rule"
        db.add(RuleThreshold(plant_id=plant.id, key=key, category=cat, value_num=val_num, value_text=val_text, unit=r.get("unit") or "", description=setting))

    extra_thresholds = [
        ("min_mv_samples", "energy", 3.0, "", "count", "Minimum valid comparable samples for M&V"),
        ("require_good_quality_for_recovery", "rule", 1.0, "Yes", "flag", "Block recovery/M&V claims when readings are stale or missing"),
        ("max_handoff_hops", "rule", 2.0, "", "hops", "Max cross-agent trigger hop depth"),
        ("restricted_actions", "rule", None, "equipment_isolation,overtime,schedule_change,reassignment", "list", "Actions requiring explicit human approval"),
    ]
    for k, cat, vn, vt, u, desc in extra_thresholds:
        db.add(RuleThreshold(plant_id=plant.id, key=k, category=cat, value_num=vn, value_text=vt, unit=u, description=desc))

    for t in _parse_sheet(raw["Tariffs"]):
        db.add(TariffSchedule(id=t["id"], plant_id=plant.id, name=t["name"], from_hour=_as_int(t["from"]), to_hour=_as_int(t["to"]), rate_per_kwh=float(t["rate"])))

    hist_by_line: dict[str, list[dict[str, Any]]] = {}
    for h in _parse_sheet(raw["Line_History_30d"]):
        hist_by_line.setdefault(h["line"], []).append(
            {
                "date": h["date"],
                "units": _as_int(h["units"]),
                "good": _as_int(h["good"]),
                "kwh": float(h["kwh"]),
                "down_min": _as_int(h["downMin"]),
                "run_h": float(h["runH"]),
                "cost": float(h["cost"]),
                "sec": float(h["sec"]),
            }
        )
    for b in _parse_sheet(raw["Baseline_SEC"]):
        db.add(LineBaselineSec(plant_id=plant.id, line_id=b["line"], baseline_sec=float(b["baseline_sec"]), target_sec=float(b["target_sec"]), history_30d=hist_by_line.get(b["line"], []), agreement_status="synthetic_demo", baseline_source="synthetic_seed"))

    for m in _parse_sheet(raw["Maintenance_History"]):
        db.add(MaintenanceHistorySeed(id=m["id"], plant_id=plant.id, asset_id=m["asset"], days_ago=_as_int(m["daysAgo"]), fault_type=m["type"], downtime_min=_as_int(m["downMin"]), cost=float(m["cost"]), status=m.get("status") or "Closed"))

    for s in _parse_sheet(raw["Safety_History"]):
        db.add(SafetyHistorySeed(id=s["id"], plant_id=plant.id, zone_id=s["zone"], days_ago=_as_int(s["daysAgo"]), incident_type=s["type"], severity=s["severity"], status=s.get("status") or "Closed", capa_note=s.get("capa") or "CAPA closed"))

    for sh in _parse_sheet(raw["Shifts"]):
        db.add(Shift(id=sh["id"], plant_id=plant.id, name=sh["name"], start_hour=_as_int(sh["start"]), end_hour=_as_int(sh["end"]), label=sh["label"]))
    db.flush()

    for idx, e in enumerate(_parse_sheet(raw["Employees"])):
        rest_h = 9.0 if idx % 19 == 7 else 12.5
        db.add(Employee(id=e["id"], plant_id=plant.id, name=e["name"], role=e["role"], department=e["dept"], line_id=e.get("line") or None, shift_id=e["shift"], ot_week_hours=float(e.get("otWeek") or 0.0), hours_since_last_shift=rest_h, weekly_off=_as_bool(e.get("weeklyOff")), on_leave=_as_bool(e.get("onLeave")), absent=False))
    db.flush()

    for sk in _parse_sheet(raw["Employee_Skills"]):
        db.add(EmployeeSkill(employee_id=sk["emp"], skill_name=sk["skill"], level=_as_int(sk.get("level"), 1)))
    for ct in _parse_sheet(raw["Certifications"]):
        db.add(Certification(employee_id=ct["emp"], cert_name=ct["cert"], skill_name=ct["skill"], expires_on=ct["expires"], expired=_as_bool(ct.get("expired"))))

    for usr in _parse_sheet(raw["Users"]):
        db.add(AppUser(id=usr["id"], plant_id=plant.id, role=usr["role"], name=usr["name"], employee_id=usr.get("emp") or None))
    _seed_role_permissions(db, plant.id)

    _seed_baseline_readings(db, plant.id, SIM_BASE_UTC)

    db.add(
        SimulationRun(
            id="SIM-PL-01",
            plant_id=plant.id,
            scenario_key="normal_operation",
            status="idle",
            sim_time_utc=SIM_BASE_UTC,
            step_index=0,
            live_stream_active=False,
            tick_interval_s=2.0,
            log_entries=[{"ts_utc": SIM_BASE_UTC.isoformat(), "message": "Synthetic Plant 01 baseline initialized (Advisory Mode)."}],
        )
    )
    from app.services.recovery_coordinator import log_audit

    log_audit(
        db,
        plant_id=plant.id,
        actor_role="System",
        actor_name="Seed Initializer",
        kind="seed",
        message="Seeded synthetic Plant 01 master data, 106 tag mappings, 150 employees, 4 production orders, and baseline telemetry.",
        at_utc=SIM_BASE_UTC,
    )

    _seed_vendors_absences_attrition(db, "PL-01")
    _seed_second_plant(db)
    _seed_europe_plant(db)
    for seeded_plant_id in ("PL-01", "PL-02", "PL-03"):
        _seed_action_policies(db, seeded_plant_id)
    db.commit()
    return {"zones": len(zones_rows), "lines": len(lines_rows), "assets": len(asset_rows), "sensors": len(sensor_rows), "employees": 150}


def _seed_baseline_readings(db: Session, plant_id: str, ts_utc: datetime) -> None:
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        raise ValueError("Synthetic data setup requires a synthetic plant.")
    tags = db.scalars(select(TagMapping).where(TagMapping.plant_id == plant_id)).all()
    lines = {line.id: line for line in db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id)).all()}
    asset_line = {}
    deps = db.scalars(select(AssetDependency).where(AssetDependency.plant_id == plant_id)).all()
    for d in deps:
        if d.downstream_line_id and d.upstream_asset_id not in asset_line:
            asset_line[d.upstream_asset_id] = d.downstream_line_id

    for t in tags:
        db.add(
            TelemetryReading(
                plant_id=plant_id,
                sensor_id=t.id,
                asset_id=t.asset_id,
                line_id=asset_line.get(t.asset_id),
                ts_utc=ts_utc,
                value=t.nominal_value,
                unit=t.unit,
                quality_flag="good",
                source_system=t.source_protocol,
                config_version=t.config_version,
                is_synthetic=True,
            )
        )
    for line in lines.values():
        if not line.is_synthetic:
            continue
        line.state_source = "synthetic_seed"
        line.state_observed_at_utc = ts_utc
        line.source_updated_at_utc = ts_utc
        line.status = "running"
        line.output_factor = 1.0
        line.current_kw = round(line.base_kw * 0.74, 2)
        line.units_per_hour_actual = line.rated_uph
        line.status_reason = None


def reset_runtime_state(db: Session, plant_id: str = "PL-01") -> None:
    """Clear runtime records scoped strictly to plant_id and restore clean synthetic baseline."""
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        raise ValueError("Synthetic data setup requires a synthetic plant.")
    case_ids_stmt = select(IncidentCase.id).where(IncidentCase.plant_id == plant_id)
    session_ids_stmt = select(CopilotSession.id).where(CopilotSession.plant_id == plant_id)

    db.execute(delete(CopilotMessage).where(CopilotMessage.session_id.in_(session_ids_stmt)))
    db.execute(delete(CopilotSession).where(CopilotSession.plant_id == plant_id))
    db.execute(delete(ShiftHandover).where(ShiftHandover.plant_id == plant_id))
    db.execute(delete(NotificationDelivery).where(NotificationDelivery.plant_id == plant_id))
    db.execute(delete(Notification).where(Notification.plant_id == plant_id))
    db.execute(delete(WorkforceCandidateEval).where(WorkforceCandidateEval.case_id.in_(case_ids_stmt)))
    db.execute(
        delete(WorkforceAbsenceRecord).where(
            WorkforceAbsenceRecord.plant_id == plant_id,
            WorkforceAbsenceRecord.source_system != "synthetic_seed",
        )
    )
    db.execute(
        delete(WorkforceAttritionRecord).where(
            WorkforceAttritionRecord.plant_id == plant_id,
            WorkforceAttritionRecord.source_system != "synthetic_seed",
        )
    )
    db.execute(delete(EhsAssuranceRecord).where(EhsAssuranceRecord.plant_id == plant_id))
    db.execute(delete(EhsIncident).where(EhsIncident.plant_id == plant_id))
    db.execute(delete(EhsRiskMatrix).where(EhsRiskMatrix.plant_id == plant_id))
    db.execute(delete(ManualIssueReport).where(ManualIssueReport.plant_id == plant_id))
    db.execute(delete(ManualProductionObservation).where(ManualProductionObservation.plant_id == plant_id))
    db.execute(delete(LineStateTransition).where(LineStateTransition.plant_id == plant_id))
    db.execute(delete(RecoveryVerificationWindow).where(RecoveryVerificationWindow.plant_id == plant_id))
    db.execute(delete(PayrollSettlement).where(PayrollSettlement.case_id.in_(case_ids_stmt)))
    db.execute(delete(PermitToWorkStatus).where(PermitToWorkStatus.case_id.in_(case_ids_stmt)))
    db.execute(delete(EnergyMvWindowEvidence).where(EnergyMvWindowEvidence.case_id.in_(case_ids_stmt)))
    db.execute(delete(EnergyBaselineMv).where(EnergyBaselineMv.case_id.in_(case_ids_stmt)))
    db.execute(delete(CaseImpactEntry).where(CaseImpactEntry.case_id.in_(case_ids_stmt)))
    db.execute(delete(CmmsWorkRequestDraft).where(CmmsWorkRequestDraft.case_id.in_(case_ids_stmt)))
    db.execute(delete(ActionCommitment).where(ActionCommitment.case_id.in_(case_ids_stmt)))
    db.execute(delete(AgentRunStep).where(AgentRunStep.plant_id == plant_id))
    db.execute(delete(ShadowDecision).where(ShadowDecision.plant_id == plant_id))
    db.execute(delete(ActionTrackRecord).where(ActionTrackRecord.plant_id == plant_id))
    db.execute(delete(ProactiveBrief).where(ProactiveBrief.plant_id == plant_id))
    db.execute(delete(EnergyBaselineModel).where(EnergyBaselineModel.plant_id == plant_id))
    db.execute(delete(EquipmentConditionRecord).where(EquipmentConditionRecord.plant_id == plant_id))
    db.execute(delete(AgentExecutionRun).where(AgentExecutionRun.plant_id == plant_id))
    db.execute(delete(EventIngestJob).where(EventIngestJob.plant_id == plant_id))
    max_cleared_outbox = db.scalar(
        select(func.max(LiveStreamOutbox.id)).where(LiveStreamOutbox.plant_id == plant_id)
    )
    if max_cleared_outbox:
        wm = db.get(LiveStreamWatermark, plant_id)
        now_wm = utcnow()
        if not wm:
            db.add(
                LiveStreamWatermark(
                    plant_id=plant_id,
                    pruned_through_id=int(max_cleared_outbox),
                    pruned_total=0,
                    last_pruned_at_utc=now_wm,
                    updated_at_utc=now_wm,
                )
            )
        else:
            wm.pruned_through_id = max(int(wm.pruned_through_id), int(max_cleared_outbox))
            wm.last_pruned_at_utc = now_wm
            wm.updated_at_utc = now_wm
    db.execute(delete(LiveStreamOutbox).where(LiveStreamOutbox.plant_id == plant_id))
    db.execute(delete(VerificationRecord).where(VerificationRecord.case_id.in_(case_ids_stmt)))
    db.execute(delete(ApprovalRecord).where(ApprovalRecord.case_id.in_(case_ids_stmt)))
    db.execute(delete(ScheduledJob).where(ScheduledJob.plant_id == plant_id))
    db.execute(delete(WorkAction).where(WorkAction.case_id.in_(case_ids_stmt)))
    db.execute(delete(AgentFinding).where(AgentFinding.case_id.in_(case_ids_stmt)))
    db.execute(delete(CaseEvent).where(CaseEvent.case_id.in_(case_ids_stmt)))
    db.execute(delete(EvidenceRef).where(EvidenceRef.case_id.in_(case_ids_stmt)))
    db.execute(delete(IncidentCase).where(IncidentCase.plant_id == plant_id))
    db.execute(delete(SourceEvent).where(SourceEvent.plant_id == plant_id))
    db.execute(delete(Alarm).where(Alarm.plant_id == plant_id))
    db.execute(delete(DataQualityEvent).where(DataQualityEvent.plant_id == plant_id))
    db.execute(delete(TelemetryReading).where(TelemetryReading.plant_id == plant_id))

    for asset in db.scalars(select(UtilityAsset).where(UtilityAsset.plant_id == plant_id)).all():
        asset.state = "normal"

    for emp in db.scalars(select(Employee).where(Employee.plant_id == plant_id)).all():
        if "-SEP-" not in emp.id:
            emp.is_active = True
        emp.absent = False
        emp.assigned_case_id = None

    for mb in db.scalars(select(MeterBoundary).where(MeterBoundary.plant_id == plant_id)).all():
        unmetered = mb.id in {"MTR-AC-02", "MTR-P2-AC-02"}
        mb.supports_idle_calc = not unmetered
        mb.supports_mv = not unmetered

    sim = db.get(SimulationRun, f"SIM-{plant_id}")
    if sim:
        sim.scenario_key = "normal_operation"
        sim.status = "idle"
        sim.sim_time_utc = SIM_BASE_UTC
        sim.step_index = 0
        sim.live_stream_active = False
        sim.log_entries = [{"ts_utc": SIM_BASE_UTC.isoformat(), "message": f"Simulation reset to clean synthetic baseline ({plant_id})."}]
        sim.updated_at_utc = utcnow()

    _seed_baseline_readings(db, plant_id, SIM_BASE_UTC)
    db.commit()
