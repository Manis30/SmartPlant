"""Build a bounded current-shift what-if from the existing eligible roster."""
from __future__ import annotations

import math
from collections import Counter
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor, resolve_plant_id
from app.core.time_utils import ensure_utc, utcnow
from app.db.session import get_db
from app.models import Certification, Employee, IncidentCase, ProductionLine, Shift, SkillDefinition, Vendor
from app.optimization.shift_cover import ShiftCoverProblem, ShiftCoverResult, StaffingCandidate, StaffingDemand, solve_shift_cover
from app.services.agents.workforce_agent import (
    _fresh_snapshot, _valid_certificate, canonical_skill_code, current_shift_for_time, evaluate_workforce_candidates,
)
from app.services.config_service import MissingPlantConfiguration, get_num_config, get_plant, get_threshold_map
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import log_audit

router = APIRouter()


class CoverageNeed(StaffingDemand):
    line_id: str = Field(min_length=1, max_length=32)
    required_skill: str = Field(min_length=1, max_length=64)
    need_loto: bool = True


class CoverageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1, max_length=36)
    shift_id: str = Field(min_length=1, max_length=16)
    demands: list[CoverageNeed] = Field(min_length=1, max_length=12)


class CoverageResponse(BaseModel):
    plant_id: str
    case_id: str
    shift_id: str
    currency_code: str
    is_synthetic: bool
    audit_event_id: int
    excluded_edge_counts: dict[str, int]
    result: ShiftCoverResult


def _estimate_minor(rate: float, minutes: int) -> int:
    if not math.isfinite(rate) or not 0 <= rate <= 1_000_000:
        raise ValueError("Configured labor cost is outside supported bounds")
    total = Decimal(str(rate)) * minutes * 100 / 60
    return int(total.to_integral_value(rounding=ROUND_CEILING))


@router.post("/optimization/shift-cover", response_model=CoverageResponse)
def evaluate_shift_cover(
    body: CoverageRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> CoverageResponse:
    if actor.role not in {"Plant Manager", "Workforce Coordinator"}:
        raise HTTPException(403, detail="Plant Manager or Workforce Coordinator required.")
    plant = get_plant(db, plant_id)
    if not plant.is_synthetic and not plant.employee_analytics_enabled:
        raise HTTPException(403, detail="The plant has disabled employee analytics.")
    case = db.scalar(select(IncidentCase).where(
        IncidentCase.id == body.case_id, IncidentCase.plant_id == plant_id,
        IncidentCase.is_synthetic.is_(plant.is_synthetic), IncidentCase.status != "Closed",
    ))
    shift = db.scalar(select(Shift).where(Shift.id == body.shift_id, Shift.plant_id == plant_id))
    if not case or not shift:
        raise HTTPException(404, detail="An open case and shift in the selected plant are required.")
    if len({need.demand_id for need in body.demands}) != len(body.demands):
        raise HTTPException(422, detail="Demand IDs must be unique.")
    requested_lines = {need.line_id for need in body.demands}
    plant_lines = set(db.scalars(select(ProductionLine.id).where(
        ProductionLine.id.in_(requested_lines), ProductionLine.plant_id == plant_id,
        ProductionLine.is_synthetic.is_(plant.is_synthetic),
    )))
    if requested_lines != plant_lines or not requested_lines.issubset(case.affected_lines or []):
        raise HTTPException(422, detail="Staffing demand must target lines affected by the case.")
    if not plant.currency_code:
        raise HTTPException(422, detail="Plant currency must be configured.")
    now = utcnow()
    zone = ZoneInfo(plant.timezone)
    try:
        active_shift = current_shift_for_time(db, now, plant_id)
        max_age = get_num_config(get_threshold_map(db, plant_id), "workforce_roster_max_age_seconds", 86400)
    except MissingPlantConfiguration as exc:
        raise HTTPException(422, detail=f"Plant configuration required for {exc.key}.") from exc
    if (
        active_shift != shift.id or not 0 <= shift.start_hour < 24
        or not 0 <= shift.end_hour <= 24 or shift.start_hour == shift.end_hour
    ):
        raise HTTPException(422, detail="Staffing scenarios require a configured, currently active shift.")
    local_now = now.astimezone(zone)
    end_day = local_now.date()
    if shift.end_hour == 24 or (shift.start_hour > shift.end_hour and local_now.hour >= shift.start_hour):
        end_day += timedelta(days=1)
    shift_end = ensure_utc(local_now.replace(
        year=end_day.year, month=end_day.month, day=end_day.day,
        hour=shift.end_hour % 24, minute=0, second=0, microsecond=0, fold=0,
    ))
    remaining = int((shift_end - now).total_seconds() // 60)
    if remaining <= 0 or any(need.minutes > remaining for need in body.demands):
        raise HTTPException(422, detail="Each proposed job must fit inside the remaining shift.")

    employees = {row.id: row for row in db.scalars(select(Employee).where(
        Employee.plant_id == plant_id, Employee.is_synthetic.is_(plant.is_synthetic), Employee.is_active.is_(True),
    ).order_by(Employee.id).limit(251))}
    if len(employees) > 250:
        raise HTTPException(422, detail="This scenario supports up to 250 active roster records.")
    definitions = {row.code: row for row in db.scalars(select(SkillDefinition).where(
        SkillDefinition.plant_id == plant_id,
        SkillDefinition.code.in_(sorted({canonical_skill_code(need.required_skill) for need in body.demands})),
    ))}
    certificates: dict[str, list[Certification]] = {}
    for cert in db.scalars(select(Certification).where(Certification.employee_id.in_(employees))):
        certificates.setdefault(cert.employee_id, []).append(cert)
    vendor_count = Counter(employee.vendor_id for employee in employees.values() if employee.vendor_id)
    vendors = {row.id: row for row in db.scalars(select(Vendor).where(
        Vendor.plant_id == plant_id, Vendor.is_synthetic.is_(plant.is_synthetic),
        Vendor.id.in_(vendor_count), Vendor.active.is_(True),
    )) if 0 < vendor_count[row.id] <= (row.contract_headcount_cap or 0) <= 500
        and (plant.is_synthetic or _fresh_snapshot(row.capacity_observed_at_utc, now, max_age))}

    excluded: Counter[str] = Counter()
    candidates = []
    for need in body.demands:
        skill = canonical_skill_code(need.required_skill)
        try:
            eligible, _ = evaluate_workforce_candidates(
                db, required_skill=skill, target_shift=shift.id, target_line_id=need.line_id,
                need_loto=need.need_loto, case_id=case.id, persist=False, plant_id=plant_id,
            )
        except MissingPlantConfiguration as exc:
            raise HTTPException(422, detail=f"Plant configuration required for {exc.key}.") from exc
        required_certs = {"LOTO"} if need.need_loto else set()
        if skill in definitions and definitions[skill].requires_certification:
            required_certs.add(skill)
        last_day = (now + timedelta(minutes=need.minutes, microseconds=-1)).astimezone(zone).date()
        for row in eligible:
            employee = employees.get(row.employee_id)
            if employee is None or employee.weekly_off:
                excluded["weekly_off_or_roster_scope"] += 1
                continue
            if not all(any(
                canonical_skill_code(cert.skill_code or cert.skill_name) == code and _valid_certificate(cert, last_day)
                for cert in certificates.get(employee.id, [])
            ) for code in required_certs):
                excluded["certification_through_work_end_unavailable"] += 1
                continue
            capacity = employee.recovery_assignable_minutes
            if capacity is None and plant.is_synthetic:
                capacity = min(remaining, 1440)
            if capacity is None or (not plant.is_synthetic and not _fresh_snapshot(
                employee.recovery_capacity_as_of_utc, now, max_age,
            )) or capacity < need.minutes:
                excluded["current_assignable_minutes_unavailable_or_insufficient"] += 1
                continue
            vendor = vendors.get(employee.vendor_id) if (employee.employment_type == "contractor" and employee.vendor_id) else None
            if employee.employment_type == "contractor" and vendor is None:
                excluded["vendor_capacity_unverified_or_exceeded"] += 1
                continue
            observed_ot = employee.ot_week_hours
            if observed_ot is None or not math.isfinite(observed_ot) or not 0 <= observed_ot <= 168:
                excluded["weekly_overtime_observation_unavailable"] += 1
                continue
            try:
                vendor_cost = _estimate_minor(vendor.hourly_rate, need.minutes) if vendor else 0
            except ValueError:
                excluded["vendor_rate_unavailable"] += 1
                continue
            candidates.append(StaffingCandidate(
                employee_id=employee.id, demand_id=need.demand_id, assignable_minutes=capacity,
                weekly_off=employee.weekly_off, requires_approval=row.requires_approval or vendor is not None,
                overtime_cost_minor=0, vendor_cost_minor=vendor_cost,
                recent_overtime_minutes=round(observed_ot * 60), vendor_id=vendor.id if vendor else None,
            ))

    result = solve_shift_cover(ShiftCoverProblem(
        demands=[StaffingDemand(demand_id=row.demand_id, headcount=row.headcount, minutes=row.minutes) for row in body.demands],
        candidates=candidates, vendor_caps={key: row.contract_headcount_cap for key, row in vendors.items()},
    ))
    audit = log_audit(
        db, plant_id=plant_id, case_id=case.id, actor_role=actor.role, actor_name=actor.actor_name,
        actor_issuer=actor.issuer, actor_subject=actor.subject, kind="shift_cover_scenario_evaluated",
        message="Evaluated an advisory current-shift staffing scenario.",
        details={
            "shift_id": shift.id, "is_synthetic": plant.is_synthetic, "currency_code": plant.currency_code,
            "demands": [need.model_dump() for need in body.demands], "status": result.status,
            "uncovered": result.uncovered, "excluded_edge_counts": dict(excluded),
            "result": {
                "status": result.status, "assignment_count": len(result.assignments),
                "overtime_cost_minor": result.overtime_cost_minor, "vendor_cost_minor": result.vendor_cost_minor,
                "uncovered": result.uncovered,
            },
            "vendor_capacity_observations": [
                {"vendor_id": row.id, "cap": row.contract_headcount_cap,
                 "as_of": row.capacity_observed_at_utc.isoformat() if row.capacity_observed_at_utc else None}
                for row in vendors.values()
            ],
        }, at_utc=now,
    )
    live_bus.emit_durable(
        db, event_type="optimization_evaluated", plant_id=plant_id, case_id=case.id, audit_event_id=audit.id,
        data={"plant_id": plant_id, "case_id": case.id, "status": result.status},
    )
    db.commit()
    return CoverageResponse(
        plant_id=plant_id, case_id=case.id, shift_id=shift.id, currency_code=plant.currency_code,
        is_synthetic=plant.is_synthetic, audit_event_id=audit.id, excluded_edge_counts=dict(excluded), result=result,
    )
