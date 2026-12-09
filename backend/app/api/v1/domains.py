from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import (
    AgentFinding,
    ApprovalRecord,
    EhsIncident,
    Employee,
    EnergyBaselineMv,
    IncidentCase,
    Plant,
    ProductionLine,
    Shift,
    ShiftHandover,
    SimulationRun,
    TagMapping,
    TelemetryReading,
    WorkAction,
    WorkforceCandidateEval,
)
from app.schemas.api import (
    EhsReportRequest,
    EnergyTriggerRequest,
    UtilityInjectRequest,
    WorkforceAbsenceRequest,
)
from app.services.agents.energy_agent import (
    compute_energy_overview,
    create_pending_mv_record,
    evaluate_energy_mv,
)
from app.services.agents.workforce_agent import (
    current_shift_for_time,
    evaluate_workforce_candidates,
)
from app.services.config_service import get_plant
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    append_case_event,
    compute_priority_rank,
    create_evidence,
    generate_shift_handover,
    open_ehs_human_case,
    process_utility_sensor_event,
)
from app.services.serializers import serialize_case_detail

router = APIRouter()


def _sim_now(db: Session):
    sim = db.get(SimulationRun, "SIM-CURRENT")
    return sim.sim_time_utc if sim else utcnow()


@router.post("/events/utility")
def inject_utility_event(
    body: UtilityInjectRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    tag = db.get(TagMapping, body.sensor_id)
    if not tag:
        raise HTTPException(status_code=404, detail=f"Sensor '{body.sensor_id}' not found")
    now = ensure_utc(_sim_now(db))
    for idx, val in enumerate(body.values):
        ts = now + timedelta(seconds=idx) - timedelta(seconds=body.age_offset_s)
        db.add(
            TelemetryReading(
                plant_id=tag.plant_id,
                sensor_id=tag.id,
                asset_id=tag.asset_id,
                ts_utc=ts,
                value=val,
                unit=tag.unit,
                quality_flag=body.quality_flag,
                source_system=tag.source_protocol,
                config_version=tag.config_version,
                is_synthetic=True,
            )
        )
    db.flush()
    ev_ts = now + timedelta(seconds=max(0, len(body.values) - 1))
    idem = body.idempotency_key or f"manual-{body.sensor_id}-{int(ev_ts.timestamp())}"
    res = process_utility_sensor_event(
        db,
        sensor_id=body.sensor_id,
        idempotency_key=idem,
        now_utc=ev_ts,
        actor=actor,
    )
    return res


@router.get("/energy/overview")
def energy_overview(db: Session = Depends(get_db)) -> dict[str, Any]:
    plant = get_plant(db)
    tz = plant.timezone
    now_utc = _sim_now(db)
    ov = compute_energy_overview(db, now_utc)
    return {
        "current_tariff": ov["current_tariff"],
        "line_sec": ov["line_sec"],
        "power_factor": ov["power_factor"],
        "mv_records": [
            {
                "id": m.id,
                "mv_code": m.mv_code,
                "case_id": m.case_id,
                "line_id": m.line_id,
                "asset_id": m.asset_id,
                "measure_type": m.measure_type,
                "est_kwh": m.est_kwh,
                "est_inr": m.est_inr,
                "baseline_kwh": m.baseline_kwh,
                "baseline_sec": m.baseline_sec,
                "post_action_kwh": m.post_action_kwh,
                "post_action_units": m.post_action_units,
                "measured_savings_kwh": m.measured_savings_kwh,
                "measured_savings_inr": m.measured_savings_inr,
                "quality_passed": m.quality_passed,
                "boundary_supported": m.boundary_supported,
                "status": m.status,
                "rejection_reason": m.rejection_reason,
                "methodology": m.methodology,
                "window_start_local": to_plant_local_iso(m.window_start_utc, tz),
                "window_end_local": to_plant_local_iso(m.window_end_utc, tz),
                "evaluated_at_local": to_plant_local_iso(m.evaluated_at_utc, tz),
            }
            for m in ov["mv_records"]
        ],
    }


@router.post("/energy/mv/{mv_id}/evaluate")
def evaluate_mv_endpoint(
    mv_id: str,
    force_insufficient_window: bool = False,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        mv = evaluate_energy_mv(
            db,
            mv_id=mv_id,
            now_utc=_sim_now(db),
            force_insufficient_window=force_insufficient_window,
        )
        db.commit()
        live_bus.publish("mv_evaluated", {"mv_code": mv.mv_code, "status": mv.status})
        return {"mv_code": mv.mv_code, "status": mv.status, "rejection_reason": mv.rejection_reason, "measured_savings_kwh": mv.measured_savings_kwh}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/energy/trigger")
def trigger_energy_case(
    body: EnergyTriggerRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Synthetic Energy domain entry point (ToU shift / air leak / PF / standby)."""
    plant = get_plant(db)
    now = _sim_now(db)
    case_cnt = len(db.scalars(select(IncidentCase.id)).all()) + 1
    case_id = str(uuid.uuid4())
    case_code = f"CS-{1040 + case_cnt}"
    line = db.get(ProductionLine, body.line_id) if body.line_id else None
    est_kwh = 0.0 if body.measure_type == "tou_shift" else 160.0
    est_inr = 1325.0 if body.measure_type == "tou_shift" else 1264.0

    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=False,
        severity="Medium",
        stopped_lines_count=0,
        output_loss_uph=0.0,
        max_urgency_weight=1.1,
        est_downtime_min=0,
        est_cost_inr=est_inr,
        confidence=0.9,
        sources=["Tariff schedule", f"Meter boundary ({body.line_id or body.asset_id})"],
    )
    case = IncidentCase(
        id=case_id,
        case_code=case_code,
        plant_id=plant.id,
        title=f"Energy opportunity ({body.measure_type.replace('_', ' ')}) — {body.line_id or body.asset_id}",
        cause=f"Energy Agent detected {body.measure_type} opportunity (estimate pending M&V).",
        primary_domain="energy",
        domains_involved=["energy", "workforce"] if body.measure_type == "tou_shift" else ["energy", "utilities"],
        affected_zones=[line.zone_id] if line else ["Z05"],
        affected_lines=[body.line_id] if body.line_id else [],
        affected_assets=[body.asset_id] if body.asset_id else [],
        severity="Medium",
        status="Pending Approval",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=0.9,
        business_impact={"estimated_avoidable_kwh": est_kwh, "estimated_avoidable_inr": est_inr, "is_synthetic": True},
        owner_role="Energy Manager",
        owner_name="Rohit Venkatesh",
        ack_status="Pending",
        ack_due_utc=ensure_utc(now) + timedelta(seconds=300),
        opened_at_utc=ensure_utc(now),
        config_version=plant.config_version,
        is_synthetic=True,
    )
    db.add(case)
    db.flush()

    ev = create_evidence(
        db,
        case_id=case.id,
        evidence_type="METER",
        source="Energy Analytics",
        description=f"Estimated opportunity: {est_kwh} kWh / ₹{est_inr:.0f} (ESTIMATE — M&V pending)",
        at_utc=now,
    )
    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="energy",
            finding_type=f"ENERGY_{body.measure_type.upper()}",
            title=case.title,
            summary=f"Estimated ₹{est_inr:.0f} saving. Requires schedule/crew approval and comparable post-action M&V.",
            severity="Medium",
            confidence=0.9,
            evidence_ids=[ev.evidence_code],
            metrics={"est_kwh": est_kwh, "est_inr": est_inr},
            is_deterministic=True,
            created_at_utc=ensure_utc(now),
        )
    )
    create_pending_mv_record(
        db,
        case_id=case.id,
        line_id=body.line_id,
        asset_id=body.asset_id,
        measure_type=body.measure_type,
        est_kwh=est_kwh,
        est_inr=est_inr,
        now_utc=now,
    )
    act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
    db.add(
        WorkAction(
            id=str(uuid.uuid4()),
            action_code=f"ACT-{1000 + act_cnt}",
            case_id=case.id,
            domain="energy",
            action_kind=f"en_{body.measure_type}",
            title=f"Execute {body.measure_type.replace('_', ' ')} on {body.line_id or body.asset_id}",
            description="Requires human approval for production schedule/load shift.",
            line_id=body.line_id,
            asset_id=body.asset_id,
            owner_role="Energy Manager",
            owner_name="Rohit Venkatesh",
            requires_approval=True,
            restricted_action_type="schedule_change",
            status="Pending Approval",
            created_at_utc=ensure_utc(now),
        )
    )
    db.add(
        ApprovalRecord(
            id=str(uuid.uuid4()),
            case_id=case.id,
            plan_version=1,
            level=0,
            action_scope=f"Schedule / load change for {body.measure_type}",
            restricted_action_type="schedule_change",
            required_roles=["Energy Manager", "Shift Lead"],
            status="Pending",
            created_at_utc=ensure_utc(now),
        )
    )
    append_case_event(
        db,
        case,
        event_kind="energy_triggered",
        to_status="Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Energy opportunity {case_code} opened; pending M&V created.",
        at_utc=now,
    )
    db.commit()
    live_bus.publish("case_opened", {"case_id": case.id, "case_code": case.case_code})
    return serialize_case_detail(db, case, plant.timezone)


@router.get("/workforce/overview")
def workforce_overview(
    shift_id: str | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    now = _sim_now(db)
    target_shift = shift_id or current_shift_for_time(db, now)
    lines = db.scalars(select(ProductionLine).order_by(ProductionLine.id)).all()
    employees = db.scalars(select(Employee).order_by(Employee.id)).all()
    shifts = db.scalars(select(Shift)).all()

    staffing = []
    for l in lines:
        present = [
            e
            for e in employees
            if e.shift_id == target_shift and e.line_id == l.id and not e.on_leave and not e.absent and not e.weekly_off
        ]
        gap = max(0, l.required_crew - len(present))
        staffing.append(
            {
                "line_id": l.id,
                "line_name": l.name,
                "required": l.required_crew,
                "present": len(present),
                "gap": gap,
            }
        )

    recent_evals = db.scalars(
        select(WorkforceCandidateEval)
        .order_by(desc(WorkforceCandidateEval.evaluated_at_utc), desc(WorkforceCandidateEval.eligible))
        .limit(30)
    ).all()

    return {
        "target_shift": target_shift,
        "shifts": [{"id": s.id, "name": s.name, "label": s.label} for s in shifts],
        "staffing": staffing,
        "candidate_evals": [
            {
                "employee_id": w.employee_id,
                "employee_name": w.employee_name,
                "employee_role": w.employee_role,
                "case_id": w.case_id,
                "required_skill": w.required_skill,
                "eligible": w.eligible,
                "rank_score": w.rank_score,
                "est_ot_cost_inr": w.est_ot_cost_inr,
                "reasons": w.reasons,
                "excluded_reasons": w.excluded_reasons,
                "selected_for_action": w.selected_for_action,
            }
            for w in recent_evals
        ],
        "employees_sample": [
            {
                "id": e.id,
                "name": e.name,
                "role": e.role,
                "department": e.department,
                "shift_id": e.shift_id,
                "line_id": e.line_id,
                "ot_week_hours": e.ot_week_hours,
                "hours_since_last_shift": e.hours_since_last_shift,
                "weekly_off": e.weekly_off,
                "on_leave": e.on_leave,
                "absent": e.absent,
            }
            for e in employees[:60]
        ],
    }


@router.get("/workforce/candidates")
def search_workforce_candidates(
    skill: str = "Compressor Maintenance",
    shift_id: str | None = None,
    line_id: str | None = None,
    need_loto: bool = True,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    now = _sim_now(db)
    sh = shift_id or current_shift_for_time(db, now)
    eligible, excluded = evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=sh,
        target_line_id=line_id,
        need_loto=need_loto,
        persist=False,
    )
    return {
        "shift": sh,
        "required_skill": skill,
        "eligible": [c.__dict__ for c in eligible],
        "excluded": [c.__dict__ for c in excluded[:25]],
    }


@router.post("/workforce/absence")
def report_workforce_absence(
    body: WorkforceAbsenceRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Synthetic Workforce domain entry point: report an operator absent and open a cover case."""
    emp = db.get(Employee, body.employee_id)
    if not emp:
        raise HTTPException(status_code=404, detail=f"Employee '{body.employee_id}' not found")
    plant = get_plant(db)
    now = _sim_now(db)
    emp.absent = True

    skill = "CNC Operation" if emp.line_id == "LN-A" else "Assembly" if emp.line_id == "LN-B" else "Packaging" if emp.line_id == "LN-C" else "Visual QC"
    eligible, excluded = evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=emp.shift_id,
        target_line_id=emp.line_id,
        need_loto=False,
        persist=False,
    )
    chosen = eligible[0] if eligible else None

    case_cnt = len(db.scalars(select(IncidentCase.id)).all()) + 1
    case_id = str(uuid.uuid4())
    case_code = f"CS-{1040 + case_cnt}"
    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=False,
        severity="Medium",
        stopped_lines_count=0,
        output_loss_uph=12.0,
        max_urgency_weight=1.3,
        est_downtime_min=15,
        est_cost_inr=chosen.est_ot_cost_inr if chosen else 4000.0,
        confidence=0.92,
        sources=[f"Roster shift {emp.shift_id}", f"Absence {emp.id}"],
    )
    case = IncidentCase(
        id=case_id,
        case_code=case_code,
        plant_id=plant.id,
        title=f"Workforce staffing gap — {emp.line_id or emp.department} ({emp.id} absent)",
        cause=f"{emp.name} ({emp.role}) reported absent: {body.reason}",
        primary_domain="workforce",
        domains_involved=["workforce"],
        affected_zones=[],
        affected_lines=[emp.line_id] if emp.line_id else [],
        affected_assets=[],
        severity="Medium",
        status="Pending Approval",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=0.92,
        business_impact={"staffing_gap": 1, "is_synthetic": True},
        owner_role="Workforce Manager",
        owner_name="Ananya Krishnan",
        ack_status="Pending",
        ack_due_utc=ensure_utc(now) + timedelta(seconds=300),
        opened_at_utc=ensure_utc(now),
        config_version=plant.config_version,
        is_synthetic=True,
    )
    db.add(case)
    db.flush()

    evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=emp.shift_id,
        target_line_id=emp.line_id,
        need_loto=False,
        case_id=case.id,
        request_type="ABSENCE_COVER",
        persist=True,
    )
    act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
    db.add(
        WorkAction(
            id=str(uuid.uuid4()),
            action_code=f"ACT-{1000 + act_cnt}",
            case_id=case.id,
            domain="workforce",
            action_kind="wf_replace",
            title=f"Deploy {chosen.name} ({chosen.employee_id}) to {emp.line_id or emp.department}" if chosen else "Escalate unfilled shift gap",
            description="; ".join(chosen.reasons) if chosen else "No eligible candidate; escalate to Department Manager.",
            line_id=emp.line_id,
            employee_id=chosen.employee_id if chosen else None,
            owner_role="Workforce Manager",
            owner_name="Ananya Krishnan",
            requires_approval=True,
            restricted_action_type=chosen.restricted_action_type or "reassignment" if chosen else "reassignment",
            status="Pending Approval",
            created_at_utc=ensure_utc(now),
        )
    )
    db.add(
        ApprovalRecord(
            id=str(uuid.uuid4()),
            case_id=case.id,
            plan_version=1,
            level=0,
            action_scope=f"Approve overtime / reassignment for {emp.line_id or emp.department} cover",
            restricted_action_type=chosen.restricted_action_type or "reassignment" if chosen else "reassignment",
            required_roles=["Workforce Manager", "Shift Lead"],
            status="Pending",
            created_at_utc=ensure_utc(now),
        )
    )
    append_case_event(
        db,
        case,
        event_kind="workforce_absence",
        to_status="Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Absence logged for {emp.id}; {len(eligible)} eligible / {len(excluded)} excluded candidates evaluated.",
        at_utc=now,
    )
    db.commit()
    live_bus.publish("case_opened", {"case_id": case.id, "case_code": case.case_code})
    return serialize_case_detail(db, case, plant.timezone)


@router.get("/ehs/incidents")
def list_ehs_incidents(db: Session = Depends(get_db)) -> dict[str, Any]:
    plant = get_plant(db)
    tz = plant.timezone
    rows = db.scalars(select(EhsIncident).order_by(desc(EhsIncident.reported_at_utc))).all()
    return {
        "monitoring_mode": "Human-reported incidents & synthetic case evidence (no live CCTV monitoring in initial demo)",
        "incidents": [
            {
                "id": r.id,
                "ehs_code": r.ehs_code,
                "case_id": r.case_id,
                "reported_by_role": r.reported_by_role,
                "reported_by_name": r.reported_by_name,
                "zone_id": r.zone_id,
                "line_id": r.line_id,
                "incident_type": r.incident_type,
                "severity": r.severity,
                "description": r.description,
                "emergency_procedure_ref": r.emergency_procedure_ref,
                "hazard_cleared": r.hazard_cleared,
                "capa_status": r.capa_status,
                "capa_notes": r.capa_notes,
                "evidence_ids": r.evidence_ids,
                "reported_at_local": to_plant_local_iso(r.reported_at_utc, tz),
                "cleared_at_local": to_plant_local_iso(r.cleared_at_utc, tz),
            }
            for r in rows
        ],
    }


@router.post("/ehs/incidents")
def report_ehs_incident(
    body: EhsReportRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        case = open_ehs_human_case(
            db,
            zone_id=body.zone_id,
            incident_type=body.incident_type,
            severity=body.severity,
            description=body.description,
            actor=actor,
            now_utc=_sim_now(db),
        )
        plant = get_plant(db)
        return serialize_case_detail(db, case, plant.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ehs/incidents/{ehs_id}/clear")
def clear_ehs_incident(
    ehs_id: str,
    capa_notes: str = "Hazard cleared and CAPA verified by EHS Officer.",
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    inc = db.get(EhsIncident, ehs_id)
    if not inc:
        raise HTTPException(status_code=404, detail="EHS incident not found")
    now = _sim_now(db)
    inc.hazard_cleared = True
    inc.capa_status = "Closed"
    inc.capa_notes = capa_notes
    inc.cleared_at_utc = ensure_utc(now)
    db.commit()
    live_bus.publish("ehs_cleared", {"ehs_code": inc.ehs_code, "case_id": inc.case_id})
    return {"ehs_code": inc.ehs_code, "hazard_cleared": True, "capa_status": "Closed"}


@router.get("/handovers")
def list_handovers(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    plant = get_plant(db)
    tz = plant.timezone
    rows = db.scalars(select(ShiftHandover).order_by(desc(ShiftHandover.created_at_utc))).all()
    return [
        {
            "id": h.id,
            "handover_code": h.handover_code,
            "from_shift": h.from_shift,
            "to_shift": h.to_shift,
            "prepared_by_role": h.prepared_by_role,
            "prepared_by_name": h.prepared_by_name,
            "unresolved_cases": h.unresolved_cases,
            "pending_mv_records": h.pending_mv_records,
            "open_ehs_items": h.open_ehs_items,
            "readiness_score": h.readiness_score,
            "readiness_notes": h.readiness_notes,
            "draft_summary": h.draft_summary,
            "summary_source": h.summary_source,
            "created_at_local": to_plant_local_iso(h.created_at_utc, tz),
        }
        for h in rows
    ]


@router.post("/handovers")
def create_handover(
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    ho = generate_shift_handover(db, actor=actor, now_utc=_sim_now(db))
    plant = get_plant(db)
    return {
        "id": ho.id,
        "handover_code": ho.handover_code,
        "from_shift": ho.from_shift,
        "to_shift": ho.to_shift,
        "readiness_score": ho.readiness_score,
        "draft_summary": ho.draft_summary,
        "summary_source": ho.summary_source,
        "unresolved_cases": ho.unresolved_cases,
        "pending_mv_records": ho.pending_mv_records,
        "open_ehs_items": ho.open_ehs_items,
        "created_at_local": to_plant_local_iso(ho.created_at_utc, plant.timezone),
    }
