from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.time_utils import utcnow
from app.models import (
    Alarm,
    AgentFinding,
    AppRolePermission,
    AppUser,
    ApprovalRecord,
    AssetDependency,
    AuditEvent,
    CaseEvent,
    Certification,
    CopilotMessage,
    CopilotSession,
    DataQualityEvent,
    EhsIncident,
    Employee,
    EmployeeSkill,
    EnergyBaselineMv,
    EvidenceRef,
    IncidentCase,
    LineBaselineSec,
    MaintenanceHistorySeed,
    MeterBoundary,
    Notification,
    Plant,
    ProductionLine,
    ProductionOrder,
    RuleThreshold,
    SafetyHistorySeed,
    Shift,
    ShiftHandover,
    SimulationRun,
    SourceEvent,
    TagMapping,
    TariffSchedule,
    TelemetryReading,
    UtilityAsset,
    VerificationRecord,
    WorkAction,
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


def _asset_owner_role(asset_id: str) -> str:
    if asset_id.startswith("AC"):
        return "Maintenance Lead"
    if asset_id.startswith("BL"):
        return "Maintenance Lead"
    if asset_id.startswith("WT"):
        return "Maintenance Lead"
    if asset_id.startswith("EL") or asset_id.endswith("-PNL"):
        return "Maintenance Lead"
    return "Maintenance Lead"


def seed_plant_data(db: Session) -> dict[str, int]:
    """Idempotently seed Nexus Precision Manufacturing Plant 01 synthetic master data."""
    if db.scalar(select(Plant.id).where(Plant.id == "PL-01")):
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
        config_version=1,
        priority_weights=DEFAULT_RANKING_WEIGHTS,
        is_synthetic=True,
    )
    db.add(plant)
    db.flush()

    # Zones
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

    # Production lines
    for l in lines_rows:
        db.add(
            ProductionLine(
                id=l["id"],
                plant_id=plant.id,
                short_code=l["short"],
                name=l["name"],
                zone_id=l["zone"],
                required_crew=_as_int(l.get("required"), 4),
                rated_uph=float(l["rate"]),
                base_kw=float(l["baseKw"]),
                standby_frac=float(l["standbyFrac"]),
                uses_compressed_air=_as_bool(l.get("air")),
                unit_name=l.get("unit") or "units",
                status="running",
                output_factor=1.0,
                current_kw=round(float(l["baseKw"]) * 0.74, 2),
                units_per_hour_actual=float(l["rate"]),
            )
        )
    db.flush()

    # Utility assets & configurable dependencies
    asset_rows = _parse_sheet(raw["Utility_Assets"])
    asset_ids = {a["id"] for a in asset_rows}
    line_ids = {l["id"] for l in lines_rows}
    for a in asset_rows:
        db.add(
            UtilityAsset(
                id=a["id"],
                plant_id=plant.id,
                name=a["name"],
                zone_id=a["zone"],
                asset_type=a["type"],
                rated_kw=_as_float(a.get("ratedKw"), 0.0) or 0.0,
                owner_role=_asset_owner_role(a["id"]),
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

    # Tag mappings (106 sensors)
    sensor_rows = _parse_sheet(raw["Sensors"])
    for idx, s in enumerate(sensor_rows, start=1):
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

    # Synthetic Production Orders (for business impact & urgency ranking)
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
            revenue_per_hour_inr=42000.0,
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
            revenue_per_hour_inr=31000.0,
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
            revenue_per_hour_inr=22000.0,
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
            revenue_per_hour_inr=12000.0,
            status="In Progress",
        ),
    ]
    db.add_all(orders)

    # Meter Boundaries (supports idle load & M&V eligibility checks)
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

    # Configurable Rules & Thresholds
    thr_rows = _parse_sheet(raw["Config_Thresholds"])
    for r in thr_rows:
        setting = r["setting"]
        key = setting.lower().replace(" ", "_").replace("/", "_").replace("-", "_")
        val = r.get("value")
        val_num = None
        val_text = None
        try:
            val_num = float(val)
        except (TypeError, ValueError):
            val_text = str(val) if val is not None else ""
        cat = "sla" if "sla" in key or "period" in key else "energy" if any(k in key for k in ("power", "sec")) else "workforce" if any(k in key for k in ("overtime", "rest")) else "rule"
        db.add(
            RuleThreshold(
                plant_id=plant.id,
                key=key,
                category=cat,
                value_num=val_num,
                value_text=val_text,
                unit=r.get("unit") or "",
                description=setting,
            )
        )
    # Extra configurable thresholds required by prompt
    extra_thresholds = [
        ("min_mv_samples", "energy", 3.0, "", "count", "Minimum valid comparable samples for M&V"),
        ("require_good_quality_for_recovery", "rule", 1.0, "Yes", "flag", "Block recovery/M&V claims when readings are stale or missing"),
        ("max_handoff_hops", "rule", 2.0, "", "hops", "Max cross-agent trigger hop depth"),
        ("restricted_actions", "rule", None, "equipment_isolation,overtime,schedule_change,reassignment", "list", "Actions requiring explicit human approval"),
    ]
    for k, cat, vn, vt, u, desc in extra_thresholds:
        db.add(RuleThreshold(plant_id=plant.id, key=k, category=cat, value_num=vn, value_text=vt, unit=u, description=desc))

    # Tariffs
    for t in _parse_sheet(raw["Tariffs"]):
        db.add(
            TariffSchedule(
                id=t["id"],
                plant_id=plant.id,
                name=t["name"],
                from_hour=_as_int(t["from"]),
                to_hour=_as_int(t["to"]),
                rate_inr_kwh=float(t["rate"]),
            )
        )

    # Baseline SEC + 30d line history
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
                "cost_inr": float(h["cost"]),
                "sec": float(h["sec"]),
            }
        )
    for b in _parse_sheet(raw["Baseline_SEC"]):
        db.add(
            LineBaselineSec(
                plant_id=plant.id,
                line_id=b["line"],
                baseline_sec=float(b["baseline_sec"]),
                target_sec=float(b["target_sec"]),
                history_30d=hist_by_line.get(b["line"], []),
            )
        )

    # Historical Maintenance & Safety seeds
    for m in _parse_sheet(raw["Maintenance_History"]):
        db.add(
            MaintenanceHistorySeed(
                id=m["id"],
                plant_id=plant.id,
                asset_id=m["asset"],
                days_ago=_as_int(m["daysAgo"]),
                fault_type=m["type"],
                downtime_min=_as_int(m["downMin"]),
                cost_inr=float(m["cost"]),
                status=m.get("status") or "Closed",
            )
        )
    for s in _parse_sheet(raw["Safety_History"]):
        db.add(
            SafetyHistorySeed(
                id=s["id"],
                plant_id=plant.id,
                zone_id=s["zone"],
                days_ago=_as_int(s["daysAgo"]),
                incident_type=s["type"],
                severity=s["severity"],
                status=s.get("status") or "Closed",
                capa_note=s.get("capa") or "CAPA closed",
            )
        )

    # Shifts
    for sh in _parse_sheet(raw["Shifts"]):
        db.add(
            Shift(
                id=sh["id"],
                plant_id=plant.id,
                name=sh["name"],
                start_hour=_as_int(sh["start"]),
                end_hour=_as_int(sh["end"]),
                label=sh["label"],
            )
        )
    db.flush()

    # Employees (150), Skills, Certifications
    for idx, e in enumerate(_parse_sheet(raw["Employees"])):
        # Give deterministic rest hours (12h default, some with <11h to test rest-hour exclusion)
        rest_h = 9.0 if idx % 19 == 7 else 12.5
        db.add(
            Employee(
                id=e["id"],
                plant_id=plant.id,
                name=e["name"],
                role=e["role"],
                department=e["dept"],
                line_id=e.get("line") or None,
                shift_id=e["shift"],
                ot_week_hours=float(e.get("otWeek") or 0.0),
                hours_since_last_shift=rest_h,
                weekly_off=_as_bool(e.get("weeklyOff")),
                on_leave=_as_bool(e.get("onLeave")),
                absent=False,
            )
        )
    db.flush()

    for sk in _parse_sheet(raw["Employee_Skills"]):
        db.add(
            EmployeeSkill(
                employee_id=sk["emp"],
                skill_name=sk["skill"],
                level=_as_int(sk.get("level"), 1),
            )
        )
    for ct in _parse_sheet(raw["Certifications"]):
        db.add(
            Certification(
                employee_id=ct["emp"],
                cert_name=ct["cert"],
                skill_name=ct["skill"],
                expires_on=ct["expires"],
                expired=_as_bool(ct.get("expired")),
            )
        )

    # Users & Role Permissions
    for u in _parse_sheet(raw["Users"]):
        db.add(
            AppUser(
                id=u["id"],
                plant_id=plant.id,
                role=u["role"],
                name=u["name"],
                employee_id=u.get("emp") or None,
            )
        )
    role_perms = [
        ("Shift Lead", "Supervisor", 0, True, True, False, ["operations", "incident", "actions", "recovery", "energy", "workforce", "ehs", "handover"]),
        ("Maintenance Lead", "Supervisor", 0, True, True, False, ["operations", "incident", "actions", "recovery", "handover"]),
        ("Energy Manager", "Supervisor", 0, True, True, False, ["operations", "incident", "energy", "recovery", "handover"]),
        ("Workforce Manager", "Supervisor", 0, True, True, False, ["operations", "incident", "workforce", "actions", "handover"]),
        ("EHS Officer", "Supervisor", 0, True, True, False, ["operations", "incident", "ehs", "actions", "handover"]),
        ("Department Manager", "HR", 1, True, False, False, ["operations", "incident", "workforce", "actions", "handover"]),
        ("Plant Head", "Admin", 2, True, True, True, ["operations", "incident", "actions", "recovery", "energy", "workforce", "ehs", "handover"]),
        ("System Administrator", "Admin", -1, False, False, True, ["operations", "incident", "handover"]),
    ]
    for r, grp, lvl, cappr, cexec, ccfg, scr in role_perms:
        db.add(
            AppRolePermission(
                plant_id=plant.id,
                role=r,
                ui_group=grp,
                approval_level=lvl,
                can_approve=cappr,
                can_execute_actions=cexec,
                can_edit_config=ccfg,
                allowed_screens=scr,
            )
        )

    # Seed initial nominal telemetry readings (good quality)
    _seed_baseline_readings(db, plant.id, SIM_BASE_UTC)

    db.add(
        SimulationRun(
            id="SIM-CURRENT",
            plant_id=plant.id,
            scenario_key="normal_operation",
            status="idle",
            sim_time_utc=SIM_BASE_UTC,
            step_index=0,
            log_entries=[
                {
                    "ts_utc": SIM_BASE_UTC.isoformat(),
                    "message": "Synthetic plant baseline initialized (Plant 01 — Advisory Mode).",
                }
            ],
        )
    )
    db.add(
        AuditEvent(
            plant_id=plant.id,
            actor_role="System",
            actor_name="Seed Initializer",
            kind="seed",
            message="Seeded synthetic Plant 01 master data, 106 tag mappings, 150 employees, 4 production orders, and baseline telemetry.",
            created_at_utc=SIM_BASE_UTC,
        )
    )
    db.commit()
    return {
        "zones": len(zones_rows),
        "lines": len(lines_rows),
        "assets": len(asset_rows),
        "sensors": len(sensor_rows),
        "employees": 150,
    }


def _seed_baseline_readings(db: Session, plant_id: str, ts_utc: datetime) -> None:
    tags = db.scalars(select(TagMapping).where(TagMapping.plant_id == plant_id)).all()
    lines = {l.id: l for l in db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id)).all()}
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
    for l in lines.values():
        l.status = "running"
        l.output_factor = 1.0
        l.current_kw = round(l.base_kw * 0.74, 2)
        l.units_per_hour_actual = l.rated_uph
        l.status_reason = None


def reset_runtime_state(db: Session, plant_id: str = "PL-01") -> None:
    """Clear runtime incident/event/telemetry records and restore clean synthetic baseline."""
    for model in (
        CopilotMessage,
        CopilotSession,
        ShiftHandover,
        Notification,
        AuditEvent,
        WorkforceCandidateEval,
        EhsIncident,
        EnergyBaselineMv,
        VerificationRecord,
        WorkAction,
        ApprovalRecord,
        AgentFinding,
        CaseEvent,
        EvidenceRef,
        IncidentCase,
        SourceEvent,
        Alarm,
        DataQualityEvent,
        TelemetryReading,
    ):
        db.execute(delete(model))

    for asset in db.scalars(select(UtilityAsset).where(UtilityAsset.plant_id == plant_id)).all():
        asset.state = "normal"

    for emp in db.scalars(select(Employee).where(Employee.plant_id == plant_id)).all():
        emp.absent = False
        emp.assigned_case_id = None

    for mb in db.scalars(select(MeterBoundary).where(MeterBoundary.plant_id == plant_id)).all():
        mb.supports_idle_calc = mb.id != "MTR-AC-02"
        mb.supports_mv = mb.id != "MTR-AC-02"

    sim = db.get(SimulationRun, "SIM-CURRENT")
    if sim:
        sim.scenario_key = "normal_operation"
        sim.status = "idle"
        sim.sim_time_utc = SIM_BASE_UTC
        sim.step_index = 0
        sim.log_entries = [{"ts_utc": SIM_BASE_UTC.isoformat(), "message": "Simulation reset to clean synthetic baseline."}]
        sim.updated_at_utc = utcnow()

    _seed_baseline_readings(db, plant_id, SIM_BASE_UTC)
    db.commit()
