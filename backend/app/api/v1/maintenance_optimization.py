"""Advisory current-shift maintenance scheduling using case and plant evidence."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor, resolve_plant_id
from app.core.time_utils import ensure_utc, utcnow
from app.db.session import get_db
from app.models import (
    Certification, EhsIncident, Employee, IncidentCase, PermitToWorkStatus,
    ProductionLine, ProductionOrder, Shift, SkillDefinition, UtilityAsset, WorkAction,
)
from app.optimization.load_shift import SLOT_MINUTES
from app.optimization.maintenance import MaintenanceProblem, MaintenanceResult, MaintenanceTask, Window, solve_maintenance
from app.services.agents.workforce_agent import (
    _fresh_snapshot, _valid_certificate, asset_skill_requirement, canonical_skill_code,
    current_shift_for_time, evaluate_workforce_candidates,
)
from app.services.config_service import (
    MissingPlantConfiguration, get_downstream_impact_map, get_num_config, get_plant, get_threshold_map,
)
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import log_audit

router = APIRouter()
_SLOT = timedelta(minutes=SLOT_MINUTES)
_MAX_COST = Annotated[int, Field(strict=True, ge=0, le=10**7)]


class TaskScenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(min_length=1, max_length=36)
    duration_slots: int = Field(strict=True, ge=1, le=48)
    parts_ready_at_utc: AwareDatetime
    parts_source_reference: str = Field(min_length=1, max_length=160)
    permit_id: str | None = Field(default=None, max_length=96)
    crew_windows: list[Window] = Field(min_length=1, max_length=30)
    production_windows: list[Window] = Field(min_length=1, max_length=30)
    delay_cost_minor_per_slot: _MAX_COST


class MaintenanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1, max_length=36)
    starts_at_utc: AwareDatetime
    production_loss_minor_by_slot: list[_MAX_COST] = Field(min_length=1, max_length=48)
    energy_penalty_minor_by_slot: list[_MAX_COST] = Field(min_length=1, max_length=48)
    tasks: list[TaskScenario] = Field(min_length=1, max_length=12)


class MaintenanceResponse(BaseModel):
    plant_id: str
    case_id: str
    starts_at_utc: AwareDatetime
    currency_code: str
    is_synthetic: bool
    audit_event_id: int
    value_stage: Literal["estimated", "unavailable"]
    site_revalidation_required: Literal[True] = True
    result: MaintenanceResult


@router.post("/optimization/maintenance-window", response_model=MaintenanceResponse)
def evaluate_maintenance_window(
    body: MaintenanceRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> MaintenanceResponse:
    if actor.role not in {"Plant Manager", "Production Line Supervisor"}:
        raise HTTPException(403, detail="Plant Manager or Production Line Supervisor required.")
    plant = get_plant(db, plant_id)
    case = db.scalar(select(IncidentCase).where(
        IncidentCase.id == body.case_id, IncidentCase.plant_id == plant_id,
        IncidentCase.is_synthetic.is_(plant.is_synthetic), IncidentCase.status != "Closed",
    ))
    if case is None:
        raise HTTPException(404, detail="An open case in the selected plant is required.")
    if db.scalar(select(EhsIncident.id).where(
        EhsIncident.case_id == case.id, EhsIncident.plant_id == plant_id,
        EhsIncident.is_synthetic.is_(plant.is_synthetic), EhsIncident.hazard_cleared.is_(False),
    ).limit(1)):
        raise HTTPException(409, detail="The case has an unresolved safety incident.")
    now = utcnow()
    start = ensure_utc(body.starts_at_utc)
    horizon = len(body.production_loss_minor_by_slot)
    if start < now or start.minute % SLOT_MINUTES or start.second or start.microsecond:
        raise HTTPException(422, detail="Start must be on a future UTC 15-minute boundary.")
    if start > now + timedelta(hours=12) or not plant.currency_code:
        raise HTTPException(422, detail="A current-shift horizon and configured plant currency are required.")
    last_instant = start + horizon * _SLOT - timedelta(microseconds=1)
    try:
        shift_id = current_shift_for_time(db, now, plant_id)
        config = get_threshold_map(db, plant_id)
        freshness = get_num_config(config, "workforce_roster_max_age_seconds", 86400)
    except MissingPlantConfiguration as exc:
        raise HTTPException(422, detail=f"Plant configuration required for {exc.key}.") from exc
    shift = db.scalar(select(Shift).where(Shift.id == shift_id, Shift.plant_id == plant_id))
    if not shift or not 0 <= shift.start_hour < 24 or not 0 <= shift.end_hour <= 24 or shift.start_hour == shift.end_hour:
        raise HTTPException(422, detail="The active shift schedule is unavailable.")
    zone = ZoneInfo(plant.timezone)
    local_now = now.astimezone(zone)
    hour = local_now.hour
    within_shift = (
        shift.start_hour <= hour < shift.end_hour if shift.start_hour < shift.end_hour
        else hour >= shift.start_hour or hour < shift.end_hour
    )
    end_day = local_now.date()
    if shift.end_hour == 24 or (shift.start_hour > shift.end_hour and hour >= shift.start_hour):
        end_day += timedelta(days=1)
    shift_end = ensure_utc(local_now.replace(
        year=end_day.year, month=end_day.month, day=end_day.day,
        hour=shift.end_hour % 24, minute=0, second=0, microsecond=0, fold=0,
    ))
    if not within_shift or last_instant >= shift_end:
        raise HTTPException(422, detail="The entire scenario must fit the currently active shift.")

    action_ids = {item.action_id for item in body.tasks}
    if len(action_ids) != len(body.tasks):
        raise HTTPException(422, detail="Maintenance actions must be unique.")
    actions = {row.id: row for row in db.scalars(select(WorkAction).where(
        WorkAction.case_id == case.id, WorkAction.is_synthetic.is_(plant.is_synthetic),
        WorkAction.id.in_(action_ids), WorkAction.domain == "utilities",
        WorkAction.action_kind == "ut_restore", WorkAction.status.in_(["Assigned", "Pending Approval"]),
    ))}
    if actions.keys() != action_ids:
        raise HTTPException(422, detail="Every task must reference an open equipment-restoration action on the case.")
    prerequisite_ids = {key for row in actions.values() for key in (row.depends_on_action_ids or ())} - action_ids
    complete = set(db.scalars(select(WorkAction.id).where(
        WorkAction.case_id == case.id, WorkAction.is_synthetic.is_(plant.is_synthetic),
        WorkAction.id.in_(prerequisite_ids), WorkAction.status == "Completed",
    ))) if prerequisite_ids else set()
    if prerequisite_ids != complete:
        raise HTTPException(409, detail="Unscheduled dependencies must already be complete.")

    tasks = []
    crew_usage: Counter[str] = Counter()
    crew_caps: dict[str, int] = {}
    source_records = []
    for item in body.tasks:
        action = actions[item.action_id]
        asset = db.scalar(select(UtilityAsset).where(
            UtilityAsset.id == action.asset_id, UtilityAsset.plant_id == plant_id,
        ))
        employee = db.scalar(select(Employee).where(
            Employee.id == action.employee_id, Employee.plant_id == plant_id, Employee.is_active.is_(True),
            Employee.is_synthetic.is_(plant.is_synthetic), Employee.employment_type == "direct",
            Employee.weekly_off.is_(False), Employee.shift_id == shift_id,
        ))
        if not asset or not employee:
            raise HTTPException(422, detail="The action needs a same-plant asset and an assigned, on-shift internal employee.")
        try:
            skill, asset_loto = asset_skill_requirement(db, plant_id, asset.id)
            need_loto = asset_loto or action.requires_loto is True
            eligible, _ = evaluate_workforce_candidates(
                db, required_skill=skill, target_shift=shift_id, target_line_id=action.line_id,
                need_loto=need_loto, case_id=case.id, persist=False, plant_id=plant_id,
            )
        except MissingPlantConfiguration as exc:
            raise HTTPException(422, detail=f"Plant configuration required for {exc.key}.") from exc
        if not any(candidate.employee_id == employee.id and candidate.kind == "on_shift" for candidate in eligible):
            raise HTTPException(422, detail="The assigned employee does not meet current maintenance eligibility.")
        required_certs = {"LOTO"} if need_loto else set()
        definition = db.scalar(select(SkillDefinition).where(
            SkillDefinition.plant_id == plant_id, SkillDefinition.code == canonical_skill_code(skill),
        ))
        if definition and definition.requires_certification:
            required_certs.add(canonical_skill_code(skill))
        certs = list(db.scalars(select(Certification).where(Certification.employee_id == employee.id)))
        planned_day = last_instant.astimezone(zone).date()
        if not all(any(canonical_skill_code(cert.skill_code or cert.skill_name) == code
                       and _valid_certificate(cert, planned_day) for cert in certs) for code in required_certs):
            raise HTTPException(422, detail="Required certifications must be valid through the scenario horizon.")
        crew_usage[employee.id] += item.duration_slots * SLOT_MINUTES
        if not plant.is_synthetic and (
            employee.recovery_assignable_minutes is None
            or crew_usage[employee.id] > employee.recovery_assignable_minutes
            or not _fresh_snapshot(employee.recovery_capacity_as_of_utc, now, freshness)
        ):
            raise HTTPException(422, detail="Current permitted work-minute capacity is missing or insufficient.")
        if employee.recovery_assignable_minutes is not None:
            crew_caps[f"crew:{employee.id}"] = employee.recovery_assignable_minutes // SLOT_MINUTES

        permit = db.scalar(select(PermitToWorkStatus).where(
            PermitToWorkStatus.plant_id == plant_id, PermitToWorkStatus.case_id == case.id,
            PermitToWorkStatus.permit_id == item.permit_id,
            PermitToWorkStatus.is_synthetic.is_(plant.is_synthetic),
        )) if item.permit_id else None
        if permit:
            if (
                permit.status != "active" or permit.expires_at_utc is None
                or (not plant.is_synthetic and permit.asset_id != asset.id)
                or (permit.zone_id is not None and permit.zone_id != asset.zone_id)
                or (permit.line_id is not None and permit.line_id != action.line_id)
                or not _fresh_snapshot(permit.source_updated_at_utc, now, 300)
            ):
                raise HTTPException(422, detail="Permit is stale, inactive, or outside the task scope.")
            permit_end = min(horizon, (ensure_utc(permit.expires_at_utc) - start) // _SLOT)
            permit_windows = [Window(start=0, end=permit_end)] if permit_end > 0 else []
        elif not plant.is_synthetic or item.permit_id:
            raise HTTPException(422, detail="A current case-bound permit is required for live planning.")
        else:
            permit_windows = [Window(start=0, end=horizon)]

        downstream = get_downstream_impact_map(db, asset.id, plant_id)
        line_ids = set(downstream["lines"]) | ({action.line_id} if action.line_id else set())
        asset_ids = {asset.id, *downstream["assets"]}
        scoped_assets = set(db.scalars(select(UtilityAsset.id).where(
            UtilityAsset.plant_id == plant_id, UtilityAsset.id.in_(asset_ids),
        )))
        scoped_lines = set(db.scalars(select(ProductionLine.id).where(
            ProductionLine.plant_id == plant_id, ProductionLine.id.in_(line_ids),
            ProductionLine.is_synthetic.is_(plant.is_synthetic),
        )))
        if (
            scoped_assets != asset_ids or scoped_lines != line_ids
            or not line_ids.issubset(case.affected_lines or []) or (not line_ids and not plant.is_synthetic)
        ):
            raise HTTPException(422, detail="Task production dependencies are unavailable or outside the case scope.")
        resources = [f"crew:{employee.id}", *(f"asset:{key}" for key in sorted(asset_ids)),
                     *(f"line:{line}" for line in sorted(line_ids))]
        if len(resources) > 64:
            raise HTTPException(422, detail="The task exceeds the supported dependency count.")
        order = db.scalar(select(ProductionOrder).where(
            ProductionOrder.plant_id == plant_id, ProductionOrder.is_synthetic.is_(plant.is_synthetic),
            ProductionOrder.line_id.in_(line_ids), ProductionOrder.completed_qty < ProductionOrder.target_qty,
            ProductionOrder.status.notin_(["Completed", "Cancelled"]),
        ).order_by(ProductionOrder.due_utc, ProductionOrder.id).limit(1))
        deadline = min([start + horizon * _SLOT, *(
            ensure_utc(value) for value in (action.due_utc, order.due_utc if order else None) if value is not None
        )])
        parts_delta = ensure_utc(item.parts_ready_at_utc) - start
        ready_slot = max(0, min(horizon, -(-parts_delta // _SLOT)))
        tasks.append(MaintenanceTask(
            task_id=action.id, duration_slots=item.duration_slots, ready_slot=ready_slot,
            due_slot=max(0, (deadline - start) // _SLOT), production_windows=item.production_windows,
            crew_windows=item.crew_windows, permit_windows=permit_windows, delay_cost_minor_per_slot=item.delay_cost_minor_per_slot,
            resources=resources,
            prerequisites=sorted(set(action.depends_on_action_ids or ()) & action_ids),
        ))
        source_records.append({
            "action_id": action.id, "parts_source_reference": item.parts_source_reference,
            "parts_ready_at_utc": ensure_utc(item.parts_ready_at_utc).isoformat(),
            "permit_record_id": permit.id if permit else None,
            "limiting_order_id": order.id if order else None,
        })

    try:
        problem = MaintenanceProblem(
            tasks=tasks, production_loss_minor_by_slot=body.production_loss_minor_by_slot,
            energy_penalty_minor_by_slot=body.energy_penalty_minor_by_slot,
            resource_capacity_slots=crew_caps,
        )
    except ValidationError as exc:
        raise HTTPException(422, detail="Maintenance scenario has invalid costs or prerequisites.") from exc
    result = solve_maintenance(problem)
    audit = log_audit(
        db, plant_id=plant_id, case_id=case.id, actor_role=actor.role, actor_name=actor.actor_name,
        actor_issuer=actor.issuer, actor_subject=actor.subject, kind="maintenance_window_scenario_evaluated",
        message="Evaluated an advisory maintenance-window scenario.", details={
            "starts_at_utc": start.isoformat(), "shift_id": shift_id, "sources": source_records,
            "inputs": problem.model_dump(mode="json"), "result": result.model_dump(mode="json"),
            "currency_code": plant.currency_code, "is_synthetic": plant.is_synthetic,
        }, at_utc=now,
    )
    live_bus.emit_durable(
        db, event_type="optimization_evaluated", plant_id=plant_id, case_id=case.id,
        audit_event_id=audit.id, data={"plant_id": plant_id, "case_id": case.id, "status": result.status},
    )
    db.commit()
    return MaintenanceResponse(
        plant_id=plant_id, case_id=case.id, starts_at_utc=start, currency_code=plant.currency_code,
        is_synthetic=plant.is_synthetic, audit_event_id=audit.id,
        value_stage="estimated" if result.cost_minor is not None else "unavailable", result=result,
    )
