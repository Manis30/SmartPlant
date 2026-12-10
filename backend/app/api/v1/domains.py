from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_execute, resolve_actor, resolve_plant_id
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import (
    EhsIncident,
    Employee,
    EventIngestJob,
    IncidentCase,
    ProductionLine,
    Shift,
    ShiftHandover,
    SimulationRun,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
    WorkforceCandidateEval,
    Zone,
)
from app.schemas.api import (
    EhsReportRequest,
    EnergyTriggerRequest,
    UtilityInjectRequest,
    WorkforceAbsenceRequest,
    WorkforceChangeEventRequest,
)
from app.services.agents.energy_agent import compute_energy_overview, evaluate_energy_mv
from app.services.event_ingest_queue import enqueue_event_job, list_ingest_jobs, serialize_ingest_job
from app.services.impact_ledger import recalculate_case_impact_ledger
from app.services.agents.workforce_agent import (
    assess_workforce_staffing_risk,
    compute_workforce_analytics,
    current_shift_for_time,
    evaluate_workforce_candidates,
)
from app.services.config_service import get_plant
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    generate_shift_handover,
    open_ehs_human_case,
    process_energy_event,
    process_utility_sensor_event,
    process_workforce_absence_event,
    process_workforce_change_event,
)
from app.services.serializers import serialize_case_detail

router = APIRouter()


def _sim_now(db: Session, plant_id: str = "PL-01"):
    sim = db.get(SimulationRun, f"SIM-{plant_id}") or db.get(SimulationRun, "SIM-CURRENT")
    return sim.sim_time_utc if sim else utcnow()


def _accepted_job_response(job: EventIngestJob, tz: str, *, created: bool) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content={
            "accepted": True,
            "queued": True,
            "duplicate": not created,
            "advisory_only": True,
            **serialize_ingest_job(job, tz),
        },
    )


def _conflict_job_response(job: EventIngestJob, tz: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "accepted": False,
            "outcome": "conflict",
            "detail": (
                f"Idempotency key '{job.idempotency_key}' in plant '{job.plant_id}' "
                f"for domain '{job.source_domain}' already exists with a different payload."
            ),
            **serialize_ingest_job(job, tz),
        },
    )


@router.get("/events/jobs")
def list_event_ingest_jobs(
    status: Literal["queued", "processing", "retrying", "succeeded", "failed_terminal", "conflict_rejected"] | None = Query(default=None),
    source_domain: Literal["utilities", "energy", "workforce", "ehs"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return list_ingest_jobs(
        db,
        plant_id=plant_id,
        status=status,
        source_domain=source_domain,
        page=page,
        page_size=page_size,
    )


@router.get("/events/jobs/{job_id}")
def get_event_ingest_job(
    job_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    job = db.get(EventIngestJob, job_id)
    if not job or job.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Event ingest job not found in selected plant")
    plant = get_plant(db, plant_id)
    return serialize_ingest_job(job, plant.timezone)


@router.post("/events/utility")
def inject_utility_event(
    body: UtilityInjectRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    tag = db.get(TagMapping, body.sensor_id)
    if not tag or tag.plant_id != plant_id:
        raise HTTPException(status_code=404, detail=f"Sensor '{body.sensor_id}' not found for plant {plant_id}")
    plant = get_plant(db, plant_id)
    now = ensure_utc(_sim_now(db, plant_id))
    ev_ts = now + timedelta(seconds=max(0, len(body.values) - 1))
    idem = body.idempotency_key or f"manual-{plant_id}-{body.sensor_id}-{int(ev_ts.timestamp())}"

    if async_mode:
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="utilities",
            event_type="UTILITY_SIGNAL_CHECK",
            idempotency_key=idem,
            request_payload={
                "sensor_id": body.sensor_id,
                "values": body.values,
                "quality_flag": body.quality_flag,
                "age_offset_s": body.age_offset_s,
                "event_ts_utc": ev_ts.isoformat(),
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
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
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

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
    try:
        res = process_utility_sensor_event(
            db,
            sensor_id=body.sensor_id,
            idempotency_key=idem,
            now_utc=ev_ts,
            actor=actor,
            plant_id=plant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return res


@router.get("/energy/overview")
def energy_overview(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    tz = plant.timezone
    now_utc = _sim_now(db, plant_id)
    ov = compute_energy_overview(db, now_utc, plant_id=plant_id)
    return {
        "plant_id": plant_id,
        "currency_code": plant.currency_code,
        "currency_symbol": plant.currency_symbol,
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
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        mv = evaluate_energy_mv(
            db,
            mv_id=mv_id,
            now_utc=_sim_now(db, plant_id),
            force_insufficient_window=force_insufficient_window,
            trigger_kind="direct_mv_evaluation",
            expected_plant_id=plant_id,
        )
        parent_case = db.get(IncidentCase, mv.case_id)
        if not parent_case or parent_case.plant_id != plant_id:
            raise ValueError(f"M&V record '{mv_id}' not found for plant {plant_id}")
        recalculate_case_impact_ledger(db, case=parent_case, now_utc=_sim_now(db, plant_id))
        live_bus.emit_durable(
            db,
            event_type="mv_evaluated",
            data={"plant_id": plant_id, "mv_code": mv.mv_code, "status": mv.status, "case_id": mv.case_id},
            plant_id=plant_id,
            case_id=mv.case_id,
        )
        db.commit()
        return {
            "mv_code": mv.mv_code,
            "status": mv.status,
            "rejection_reason": mv.rejection_reason,
            "measured_savings_kwh": mv.measured_savings_kwh,
        }
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/energy/trigger")
def trigger_energy_case(
    body: EnergyTriggerRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    """Unified, idempotent Energy domain entry point (ToU shift / air leak / PF / standby)."""
    plant = get_plant(db, plant_id)
    now = ensure_utc(_sim_now(db, plant_id))
    idem = body.idempotency_key or f"energy-{plant_id}-{body.measure_type}-{body.line_id or body.asset_id}-{int(now.timestamp())}"
    if async_mode:
        if body.line_id:
            line = db.get(ProductionLine, body.line_id)
            if not line or line.plant_id != plant_id:
                raise HTTPException(status_code=400, detail=f"Line '{body.line_id}' does not belong to plant '{plant_id}'")
        if body.asset_id:
            asset = db.get(UtilityAsset, body.asset_id)
            if not asset or asset.plant_id != plant_id:
                raise HTTPException(status_code=400, detail=f"Asset '{body.asset_id}' does not belong to plant '{plant_id}'")
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="energy",
            event_type=f"ENERGY_{body.measure_type.upper()}",
            idempotency_key=idem,
            request_payload={
                "measure_type": body.measure_type,
                "line_id": body.line_id,
                "asset_id": body.asset_id,
                "event_ts_utc": now.isoformat(),
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        res = process_energy_event(
            db,
            measure_type=body.measure_type,
            line_id=body.line_id,
            asset_id=body.asset_id,
            idempotency_key=idem,
            actor=actor,
            now_utc=now,
            plant_id=plant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    case = db.get(IncidentCase, res["case_id"])
    if not case:
        raise HTTPException(status_code=500, detail="Energy case persistence failed")
    detail = serialize_case_detail(db, case, plant.timezone)
    detail["event_status"] = res["status"]
    return detail


@router.get("/workforce/overview")
def workforce_overview(
    shift_id: str | None = None,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    now = _sim_now(db, plant_id)
    target_shift = shift_id or current_shift_for_time(db, now, plant_id=plant_id)
    lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id).order_by(ProductionLine.id)).all()
    employees = db.scalars(
        select(Employee).where(Employee.plant_id == plant_id, Employee.is_active.is_(True)).order_by(Employee.id)
    ).all()
    shifts = db.scalars(select(Shift).where(Shift.plant_id == plant_id)).all()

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

    plant_case_ids = {c.id for c in db.scalars(select(IncidentCase).where(IncidentCase.plant_id == plant_id)).all()}
    recent_evals = (
        db.scalars(
            select(WorkforceCandidateEval)
            .where(WorkforceCandidateEval.case_id.in_(plant_case_ids))
            .order_by(desc(WorkforceCandidateEval.evaluated_at_utc), desc(WorkforceCandidateEval.eligible))
            .limit(30)
        ).all()
        if plant_case_ids
        else []
    )

    return {
        "plant_id": plant_id,
        "currency_code": plant.currency_code,
        "currency_symbol": plant.currency_symbol,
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
                "employment_type": e.employment_type,
                "vendor_id": e.vendor_id,
                "ot_week_hours": e.ot_week_hours,
                "hours_since_last_shift": e.hours_since_last_shift,
                "weekly_off": e.weekly_off,
                "on_leave": e.on_leave,
                "absent": e.absent,
            }
            for e in employees[:60]
        ],
        "workforce_risk": assess_workforce_staffing_risk(
            db,
            plant_id=plant_id,
            now_utc=now,
            shift_id=target_shift,
        ),
    }


@router.get("/workforce/analytics")
def workforce_analytics(
    start_date: date | None = None,
    end_date: date | None = None,
    interval: Literal["day", "month", "year"] = "month",
    shift_id: str | None = None,
    line_id: str | None = None,
    vendor_id: str | None = None,
    employment_type: Literal["direct", "contractor"] | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Plant-scoped synthetic workforce analytics: headcount, vendor distribution, absences, attrition, coverage & risk."""
    now = _sim_now(db, plant_id)
    return compute_workforce_analytics(
        db,
        plant_id=plant_id,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
        shift_id=shift_id,
        line_id=line_id,
        vendor_id=vendor_id,
        employment_type=employment_type,
        page=page,
        page_size=page_size,
        reference_now_utc=now,
    )


@router.get("/workforce/candidates")
def search_workforce_candidates(
    skill: str = "Compressor Maintenance",
    shift_id: str | None = None,
    line_id: str | None = None,
    need_loto: bool = True,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    now = _sim_now(db, plant_id)
    sh = shift_id or current_shift_for_time(db, now, plant_id=plant_id)
    eligible, excluded = evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=sh,
        target_line_id=line_id,
        need_loto=need_loto,
        persist=False,
        plant_id=plant_id,
    )
    return {
        "plant_id": plant_id,
        "shift": sh,
        "required_skill": skill,
        "eligible": [c.__dict__ for c in eligible],
        "excluded": [c.__dict__ for c in excluded[:25]],
    }


@router.post("/workforce/absence")
def report_workforce_absence(
    body: WorkforceAbsenceRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    """Unified, idempotent Workforce domain entry point: report an operator absent and open a cover case."""
    plant = get_plant(db, plant_id)
    now = ensure_utc(body.event_ts_utc) if body.event_ts_utc else ensure_utc(_sim_now(db, plant_id))
    idem = body.idempotency_key or f"wf-absence-{plant_id}-{body.employee_id}-{int(now.timestamp())}"
    if async_mode:
        emp = db.get(Employee, body.employee_id)
        if not emp or emp.plant_id != plant_id or not emp.is_active:
            raise HTTPException(status_code=404, detail=f"Active employee '{body.employee_id}' not found in plant '{plant_id}'")
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="workforce",
            event_type="workforce_absence",
            idempotency_key=idem,
            request_payload={
                "employee_id": body.employee_id,
                "reason": body.reason,
                "source_system": body.source_system,
                "planned": body.planned,
                "category": body.category,
                "event_ts_utc": now.isoformat(),
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        res = process_workforce_absence_event(
            db,
            employee_id=body.employee_id,
            reason=body.reason,
            idempotency_key=idem,
            actor=actor,
            now_utc=now,
            plant_id=plant_id,
            source_system=body.source_system,
            planned=body.planned,
            category=body.category,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404 if "not found" in str(exc).lower() else 400, detail=str(exc)) from exc
    case = db.get(IncidentCase, res["case_id"])
    if not case:
        raise HTTPException(status_code=500, detail="Workforce case persistence failed")
    detail = serialize_case_detail(db, case, plant.timezone)
    detail["event_status"] = res["status"]
    return detail


@router.post("/workforce/events")
def ingest_workforce_change_event(
    body: WorkforceChangeEventRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    """
    Plant-scoped, idempotent workforce change and recovery event endpoint for:
    - absence
    - separation
    - vendor_capacity_change
    - return_from_absence
    - vendor_recovery
    Recalculates affected shift/line coverage and opens or reassesses cases when thresholds change.
    """
    plant = get_plant(db, plant_id)
    default_now = ensure_utc(_sim_now(db, plant_id))
    if async_mode:
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="workforce",
            event_type="workforce_change",
            idempotency_key=body.idempotency_key,
            request_payload={
                "payload": body.model_dump(mode="json"),
                "default_now_utc": default_now.isoformat(),
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        res = process_workforce_change_event(
            db,
            payload=body,
            actor=actor,
            default_now_utc=default_now,
            plant_id=plant_id,
        )
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if "not found" in msg.lower() else 400, detail=msg) from exc
    if res.get("case_id"):
        case = db.get(IncidentCase, res["case_id"])
        if case:
            res["case"] = serialize_case_detail(db, case, plant.timezone)
    if res.get("outcome") == "conflict":
        return JSONResponse(status_code=409, content=res)
    return res


@router.get("/ehs/incidents")
def list_ehs_incidents(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    tz = plant.timezone
    rows = db.scalars(
        select(EhsIncident).where(EhsIncident.plant_id == plant_id).order_by(desc(EhsIncident.reported_at_utc))
    ).all()
    return {
        "plant_id": plant_id,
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
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    if async_mode:
        plant = get_plant(db, plant_id)
        zone = db.get(Zone, body.zone_id)
        if not zone or zone.plant_id != plant_id:
            raise HTTPException(status_code=400, detail=f"Zone '{body.zone_id}' not found in plant '{plant_id}'")
        now = ensure_utc(_sim_now(db, plant_id))
        idem = body.idempotency_key or f"ehs-{plant_id}-{body.zone_id}-{body.incident_type}-{int(now.timestamp())}"
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="ehs",
            event_type="SAFETY_EMERGENCY" if body.severity == "Critical" else "SAFETY_HAZARD",
            idempotency_key=idem,
            request_payload={
                "zone_id": body.zone_id,
                "incident_type": body.incident_type,
                "severity": body.severity,
                "description": body.description,
                "event_ts_utc": now.isoformat(),
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        case = open_ehs_human_case(
            db,
            zone_id=body.zone_id,
            incident_type=body.incident_type,
            severity=body.severity,
            description=body.description,
            actor=actor,
            now_utc=_sim_now(db, plant_id),
            plant_id=plant_id,
            idempotency_key=body.idempotency_key,
        )
        plant = get_plant(db, plant_id)
        return serialize_case_detail(db, case, plant.timezone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ehs/incidents/{ehs_id}/clear")
def clear_ehs_incident(
    ehs_id: str,
    capa_notes: str = "Hazard cleared and CAPA verified by EHS Officer.",
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_execute(actor.role, "ehs")
    inc = db.get(EhsIncident, ehs_id)
    if not inc or inc.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="EHS incident not found for plant")
    now = _sim_now(db, plant_id)
    inc.hazard_cleared = True
    inc.capa_status = "Closed"
    inc.capa_notes = capa_notes
    inc.cleared_at_utc = ensure_utc(now)
    live_bus.emit_durable(
        db,
        event_type="ehs_cleared",
        data={"plant_id": plant_id, "ehs_code": inc.ehs_code, "case_id": inc.case_id},
        plant_id=plant_id,
        case_id=inc.case_id,
    )
    db.commit()
    return {"ehs_code": inc.ehs_code, "hazard_cleared": True, "capa_status": "Closed"}


@router.get("/handovers")
def list_handovers(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    plant = get_plant(db, plant_id)
    tz = plant.timezone
    rows = db.scalars(
        select(ShiftHandover).where(ShiftHandover.plant_id == plant_id).order_by(desc(ShiftHandover.created_at_utc))
    ).all()
    return [
        {
            "id": h.id,
            "plant_id": h.plant_id,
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
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    ho = generate_shift_handover(db, actor=actor, now_utc=_sim_now(db, plant_id), plant_id=plant_id)
    plant = get_plant(db, plant_id)
    return {
        "id": ho.id,
        "plant_id": ho.plant_id,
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
