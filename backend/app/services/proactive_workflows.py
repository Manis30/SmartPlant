"""Advisory-locked proactive operational workflows (Daily Brief, Weekly Plan, Compliance Calendar)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    ApprovalRecord,
    Certification,
    ComplianceRule,
    EhsIncident,
    Employee,
    EnergyBaselineModel,
    EquipmentConditionRecord,
    IncidentCase,
    PermitToWorkStatus,
    Plant,
    ProactiveBrief,
    ProductionLine,
    ProductionOrder,
    TariffSchedule,
    Vendor,
    VerificationRecord,
    WorkAction,
)
from app.services.agents.workforce_agent import compute_absence_risk_baseline
from app.services.data_readiness import assess_plant_data_readiness
from app.services.recovery_coordinator import _acquire_xact_lock

_PROACTIVE_LOCK_NS = "proactive_workflows"


def generate_daily_brief(
    db: Session,
    *,
    plant: Plant,
    now_utc: datetime,
) -> ProactiveBrief:
    """Build or return today's plant-local Daily Brief strictly from stored evidence."""
    _acquire_xact_lock(db, _PROACTIVE_LOCK_NS, f"daily:{plant.id}")
    local_now = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone))
    period_key = local_now.date().isoformat()
    existing = db.scalar(
        select(ProactiveBrief).where(
            ProactiveBrief.plant_id == plant.id,
            ProactiveBrief.brief_type == "daily_brief",
            ProactiveBrief.period_key == period_key,
        )
    )
    if existing is not None:
        return existing

    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant.id)).all()
    open_maint = db.scalars(
        select(WorkAction)
        .join(IncidentCase, IncidentCase.id == WorkAction.case_id)
        .where(
            IncidentCase.plant_id == plant.id,
            WorkAction.action_kind == "ut_restore",
            WorkAction.status.in_(("Assigned", "In Progress", "Pending Approval")),
            WorkAction.is_synthetic.is_(plant.is_synthetic),
        )
        .limit(20)
    ).all()
    horizon_end = ensure_utc(now_utc) + timedelta(days=7)
    expiring_permits = db.scalars(
        select(PermitToWorkStatus).where(
            PermitToWorkStatus.plant_id == plant.id,
            PermitToWorkStatus.is_synthetic.is_(plant.is_synthetic),
            PermitToWorkStatus.expires_at_utc.is_not(None),
            PermitToWorkStatus.expires_at_utc <= horizon_end,
        ).limit(25)
    ).all()
    expiring_certs = db.execute(
        select(Certification.employee_id, Certification.skill_name, Certification.expires_on)
        .join(Employee, Employee.id == Certification.employee_id)
        .where(Employee.plant_id == plant.id, Employee.is_synthetic.is_(plant.is_synthetic))
        .limit(50)
    ).all()
    due_certs = [
        {"person_id": emp_id, "skill": skill, "expires_on": exp}
        for emp_id, skill, exp in expiring_certs
        if exp and exp <= (local_now.date() + timedelta(days=14)).isoformat()
    ]
    absence_baseline = compute_absence_risk_baseline(db, plant_id=plant.id, now_utc=now_utc)
    now = ensure_utc(now_utc)
    open_cases = db.scalars(
        select(IncidentCase).where(IncidentCase.plant_id == plant.id, IncidentCase.status != "Closed").limit(25)
    ).all()
    pending_approvals = db.scalars(
        select(ApprovalRecord)
        .join(IncidentCase, IncidentCase.id == ApprovalRecord.case_id)
        .where(IncidentCase.plant_id == plant.id, ApprovalRecord.status == "Pending")
        .limit(25)
    ).all()
    overdue_actions = db.scalars(
        select(WorkAction)
        .join(IncidentCase, IncidentCase.id == WorkAction.case_id)
        .where(
            IncidentCase.plant_id == plant.id,
            WorkAction.status.in_(("Pending Approval", "Assigned", "In Progress")),
            WorkAction.due_utc.is_not(None),
            WorkAction.due_utc < now,
        )
        .limit(25)
    ).all()
    open_ehs = db.scalars(
        select(EhsIncident).where(EhsIncident.plant_id == plant.id, EhsIncident.hazard_cleared.is_(False)).limit(20)
    ).all()
    degraded_lines = db.scalars(
        select(ProductionLine).where(ProductionLine.plant_id == plant.id, ProductionLine.status != "Running").limit(20)
    ).all()
    conditions = db.scalars(
        select(EquipmentConditionRecord)
        .where(EquipmentConditionRecord.plant_id == plant.id, EquipmentConditionRecord.health_index < 0.75)
        .limit(15)
    ).all()
    active_vendors = db.scalars(
        select(Vendor).where(Vendor.plant_id == plant.id, Vendor.active.is_(True)).limit(15)
    ).all()
    verified_recs = db.scalars(
        select(VerificationRecord)
        .join(IncidentCase, IncidentCase.id == VerificationRecord.case_id)
        .where(IncidentCase.plant_id == plant.id, VerificationRecord.status == "Passed")
        .order_by(VerificationRecord.verified_at_utc.desc())
        .limit(10)
    ).all()
    readiness = assess_plant_data_readiness(db, plant=plant, now_utc=now)
    readiness_warnings = [
        {"capability_id": c["capability_id"], "status": c["status"], "limitations": c.get("data_quality_limitations", [])}
        for c in readiness.get("capabilities", [])
        if c.get("status") != "Active"
    ]

    role_summaries = {
        "Plant Manager": (
            f"Admin Pulse ({period_key}): {len(open_cases)} active case(s), {len(pending_approvals)} pending approval(s), "
            f"{len(open_ehs)} unresolved hazard(s), {len(readiness_warnings)} readiness notice(s)."
        ),
        "Workforce Coordinator": (
            f"Workforce Pulse ({period_key}): {len(due_certs)} expiring certification(s), "
            f"{len(active_vendors)} active contractor vendor(s), absence baseline tracked."
        ),
        "Production Line Supervisor": (
            f"Line Pulse ({period_key}): {len(degraded_lines)} constrained line(s), {len(open_maint)} open maintenance task(s), "
            f"{len(conditions)} degraded equipment record(s), {len(expiring_permits)} expiring permit(s)."
        ),
    }
    metric_provenance = [
        {
            "metric": "open_cases_count",
            "value": len(open_cases),
            "unit": "cases",
            "entity_id": plant.id,
            "measurement_period": period_key,
            "source_timestamp_utc": now.isoformat(),
            "quality_status": "synthetic" if plant.is_synthetic else "authoritative_db",
            "source_evidence": [c.case_code for c in open_cases[:5]],
        },
        {
            "metric": "open_maintenance_actions",
            "value": len(open_maint),
            "unit": "actions",
            "entity_id": plant.id,
            "measurement_period": period_key,
            "source_timestamp_utc": now.isoformat(),
            "quality_status": "synthetic" if plant.is_synthetic else "authoritative_db",
            "source_evidence": [a.action_code for a in open_maint[:5]],
        },
    ]

    payload = {
        "period_key": period_key,
        "tariff_windows": [
            {"band": t.name, "from_hour": t.from_hour, "to_hour": t.to_hour, "rate_per_kwh": t.rate_per_kwh}
            for t in tariffs
        ],
        "maintenance_windows": [
            {"action_code": a.action_code, "asset_id": a.asset_id, "status": a.status}
            for a in open_maint
        ],
        "staffing_risk": absence_baseline,
        "expiring_permits": [
            {"permit_id": p.id, "zone_id": p.zone_id, "expires_at_utc": p.expires_at_utc.isoformat() if p.expires_at_utc else None}
            for p in expiring_permits
        ],
        "expiring_certifications": due_certs,
        "previous_shift_production_context": {
            "degraded_or_stopped_lines": [{"line_id": ln.id, "status": ln.status} for ln in degraded_lines],
        },
        "current_production_constraints": [{"line_id": ln.id, "status": ln.status} for ln in degraded_lines],
        "energy_consumption_and_intensity": {"tariff_window_count": len(tariffs), "peak_tariff_bands": [t.name for t in tariffs if t.rate_per_kwh]},
        "expected_peak_demand_risks": [c.case_code for c in open_cases if "energy" in (c.domains_involved or [])],
        "equipment_deterioration": [{"asset_id": r.asset_id, "health_index": r.health_index} for r in conditions],
        "maintenance_priorities": [{"action_code": a.action_code, "asset_id": a.asset_id, "status": a.status} for a in open_maint],
        "workforce_coverage_gaps": absence_baseline,
        "vendor_availability": [{"vendor_id": v.id, "cap": v.contract_headcount_cap} for v in active_vendors],
        "unresolved_safety_incidents": [{"incident_id": e.id, "zone_id": e.zone_id, "severity": e.severity} for e in open_ehs],
        "active_cross_domain_cases": [{"case_id": c.id, "case_code": c.case_code, "domains": c.domains_involved} for c in open_cases],
        "pending_approvals": [{"approval_id": ap.id, "scope": ap.action_scope, "type": ap.restricted_action_type} for ap in pending_approvals],
        "overdue_corrective_actions": [{"action_id": oa.id, "action_code": oa.action_code} for oa in overdue_actions],
        "recently_verified_improvements": [{"verification_id": vr.id, "domain": vr.domain} for vr in verified_recs],
        "data_readiness_warnings": readiness_warnings,
        "prioritized_recommendations": [
            {"priority": idx + 1, "case_code": c.case_code, "title": c.title, "score": c.priority_score}
            for idx, c in enumerate(sorted(open_cases, key=lambda x: x.priority_score or 0.0, reverse=True)[:5])
        ],
        "role_summaries": role_summaries,
        "metric_provenance": metric_provenance,
    }
    summary = (
        f"Daily Brief {period_key} ({plant.id}, {plant.timezone}): "
        f"{len(tariffs)} tariff window(s), {len(open_maint)} queued maintenance action(s), "
        f"{len(expiring_permits)} expiring permit(s), {len(due_certs)} expiring certification(s)."
    )
    brief = ProactiveBrief(
        id=str(uuid.uuid4()),
        plant_id=plant.id,
        brief_type="daily_brief",
        period_key=period_key,
        timezone=plant.timezone,
        summary_text=summary,
        summary_source="deterministic_fallback",
        payload=payload,
        evidence_ids=[],
        is_synthetic=plant.is_synthetic,
        generated_at_utc=utcnow(),
    )
    db.add(brief)
    db.flush()
    return brief


def generate_weekly_plan(
    db: Session,
    *,
    plant: Plant,
    now_utc: datetime,
) -> ProactiveBrief:
    """Generate idempotent plant-local weekly maintenance & compliance calendar summary."""
    _acquire_xact_lock(db, _PROACTIVE_LOCK_NS, f"weekly:{plant.id}")
    local_now = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone))
    iso_year, iso_week, _ = local_now.isocalendar()
    period_key = f"{iso_year}-W{iso_week:02d}"
    existing = db.scalar(
        select(ProactiveBrief).where(
            ProactiveBrief.plant_id == plant.id,
            ProactiveBrief.brief_type == "weekly_plan",
            ProactiveBrief.period_key == period_key,
        )
    )
    if existing is not None:
        return existing

    rules = db.scalars(select(ComplianceRule).where(ComplianceRule.plant_id == plant.id)).all()
    reviewed = [r for r in rules if r.status == "reviewed"]
    drafts = [r for r in rules if r.status == "draft"]
    orders = db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == plant.id).limit(20)).all()
    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant.id)).all()
    baselines = db.scalars(select(EnergyBaselineModel).where(EnergyBaselineModel.plant_id == plant.id, EnergyBaselineModel.is_valid.is_(True))).all()
    open_actions = db.scalars(
        select(WorkAction)
        .join(IncidentCase, IncidentCase.id == WorkAction.case_id)
        .where(IncidentCase.plant_id == plant.id, WorkAction.status.in_(("Pending Approval", "Assigned", "In Progress")))
        .limit(20)
    ).all()
    open_cases = db.scalars(
        select(IncidentCase).where(IncidentCase.plant_id == plant.id, IncidentCase.status != "Closed").limit(20)
    ).all()
    permits = db.scalars(
        select(PermitToWorkStatus).where(PermitToWorkStatus.plant_id == plant.id, PermitToWorkStatus.status == "active").limit(20)
    ).all()
    absence_baseline = compute_absence_risk_baseline(db, plant_id=plant.id, now_utc=now_utc)
    vendors = db.scalars(select(Vendor).where(Vendor.plant_id == plant.id, Vendor.active.is_(True)).limit(15)).all()
    missing_info: list[str] = []
    if not baselines:
        missing_info.append("valid_energy_baseline_model_missing")
    if not tariffs:
        missing_info.append("tariff_schedule_missing")
    summary = (
        f"Weekly Plan {period_key} ({plant.id}): "
        f"{len(reviewed)} reviewed compliance rule(s) active, {len(drafts)} draft rule(s) pending review, "
        f"{len(open_actions)} open action(s), {len(open_cases)} open case(s)."
    )
    brief = ProactiveBrief(
        id=str(uuid.uuid4()),
        plant_id=plant.id,
        brief_type="weekly_plan",
        period_key=period_key,
        timezone=plant.timezone,
        summary_text=summary,
        summary_source="deterministic_fallback",
        payload={
            "period_key": period_key,
            "reviewed_rules": [
                {"rule_code": r.rule_code, "category": r.category, "source_ref": r.source_ref}
                for r in reviewed
            ],
            "unreviewed_rules": [
                {"rule_code": r.rule_code, "category": r.category, "status": r.status}
                for r in drafts
            ],
            "production_schedules": [{"order_code": o.order_code, "line_id": o.line_id, "urgency": o.urgency_tier} for o in orders],
            "tariff_windows": [{"band": t.name, "from_hour": t.from_hour, "to_hour": t.to_hour, "rate_per_kwh": t.rate_per_kwh} for t in tariffs],
            "maintenance_recommendations": [{"action_code": a.action_code, "asset_id": a.asset_id, "requires_approval": a.requires_approval} for a in open_actions],
            "energy_optimization_opportunities": [f"Shift flexible loads out of high-rate band {t.name}" for t in tariffs if t.rate_per_kwh],
            "workforce_coverage_recommendations": {"absence_baseline": absence_baseline, "active_vendors": [v.id for v in vendors]},
            "applicable_permit_windows": [{"permit_id": p.id, "asset_id": p.asset_id, "expires_at_utc": p.expires_at_utc.isoformat() if p.expires_at_utc else None} for p in permits],
            "open_corrective_actions": [a.action_code for a in open_actions],
            "open_cases": [c.case_code for c in open_cases],
            "required_approvals": [a.action_code for a in open_actions if a.requires_approval],
            "expected_trade_offs": ["Balance deferred maintenance cost against urgent order due dates and peak tariff slots."],
            "missing_information": missing_info,
            "governance_policy": "All proactive recommendations enter the existing approval-gated work-action pipeline.",
        },
        evidence_ids=[],
        is_synthetic=plant.is_synthetic,
        generated_at_utc=utcnow(),
    )
    db.add(brief)
    db.flush()
    return brief


def run_proactive_workflows_sweep(db: Session, *, now_utc: datetime | None = None) -> int:
    """Worker-safe advisory-locked sweep generating due daily briefs and weekly plans per plant."""
    now = ensure_utc(now_utc or utcnow())
    plants = db.scalars(select(Plant).order_by(Plant.id)).all()
    generated = 0
    for plant in plants:
        got_lock = db.scalar(
            text("SELECT pg_try_advisory_xact_lock(88421004, hashtext(:pid))"),
            {"pid": plant.id},
        )
        if not got_lock:
            continue
        db.execute(text("SELECT set_config('smartplant.plant_id', :pid, true)"), {"pid": plant.id})
        generate_daily_brief(db, plant=plant, now_utc=now)
        generate_weekly_plan(db, plant=plant, now_utc=now)
        generated += 1
    return generated
