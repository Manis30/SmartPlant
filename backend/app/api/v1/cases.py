from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor
from app.core.time_utils import to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import ApprovalRecord, IncidentCase, Plant, SimulationRun, WorkAction
from app.schemas.api import ActionUpdateRequest, ApprovalDecisionRequest
from app.services.recovery_coordinator import (
    acknowledge_case,
    check_and_escalate_slas,
    decide_approval,
    record_work_action,
    run_recovery_verification,
)
from app.services.serializers import serialize_case_detail, serialize_case_summary

router = APIRouter()


def _sim_now(db: Session):
    sim = db.get(SimulationRun, "SIM-CURRENT")
    return sim.sim_time_utc if sim else utcnow()


@router.get("/cases")
def list_cases(
    status: str | None = None,
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    plant = db.get(Plant, "PL-01")
    tz = plant.timezone if plant else "Asia/Kolkata"
    stmt = select(IncidentCase).where(IncidentCase.plant_id == "PL-01")
    if status:
        stmt = stmt.where(IncidentCase.status == status)
    rows = db.scalars(stmt.order_by(desc(IncidentCase.priority_score), desc(IncidentCase.opened_at_utc))).all()
    return [serialize_case_summary(c, tz) for c in rows]


@router.get("/cases/{case_id}")
def get_case(case_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    case = db.get(IncidentCase, case_id)
    if not case:
        case = db.scalar(select(IncidentCase).where(IncidentCase.case_code == case_id))
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    plant = db.get(Plant, case.plant_id)
    tz = plant.timezone if plant else "Asia/Kolkata"
    return serialize_case_detail(db, case, tz)


@router.post("/cases/{case_id}/ack")
def ack_case_endpoint(
    case_id: str,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        case = acknowledge_case(db, case_id, actor, _sim_now(db))
        plant = db.get(Plant, case.plant_id)
        return serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/cases/{case_id}/approve")
def approve_case_endpoint(
    case_id: str,
    body: ApprovalDecisionRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        case = decide_approval(
            db,
            case_id=case_id,
            decision=body.decision,
            comment=body.comment,
            actor=actor,
            now_utc=_sim_now(db),
        )
        plant = db.get(Plant, case.plant_id)
        return serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/cases/{case_id}/actions/{action_id}")
def update_action_endpoint(
    case_id: str,
    action_id: str,
    body: ActionUpdateRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    act = db.get(WorkAction, action_id)
    if not act or act.case_id != case_id:
        raise HTTPException(status_code=404, detail="Work action not found for case")
    try:
        updated = record_work_action(
            db,
            action_id=action_id,
            operation=body.operation,
            note=body.note,
            actor=actor,
            now_utc=_sim_now(db),
            evidence_desc=body.evidence_desc,
        )
        plant = db.get(Plant, "PL-01")
        case = db.get(IncidentCase, case_id)
        return serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/cases/{case_id}/verify")
def verify_case_endpoint(
    case_id: str,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        res = run_recovery_verification(db, case_id=case_id, now_utc=_sim_now(db), actor=actor)
        plant = db.get(Plant, "PL-01")
        case = db.get(IncidentCase, case_id)
        return {"verification": res, "case": serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/actions/queue")
def action_queue(db: Session = Depends(get_db)) -> dict[str, Any]:
    plant = db.get(Plant, "PL-01")
    tz = plant.timezone if plant else "Asia/Kolkata"
    sim = db.get(SimulationRun, "SIM-CURRENT")
    now_utc = sim.sim_time_utc if sim else utcnow()

    actions = db.scalars(select(WorkAction).order_by(desc(WorkAction.created_at_utc))).all()
    approvals = db.scalars(select(ApprovalRecord).where(ApprovalRecord.status == "Pending")).all()
    cases = {c.id: c for c in db.scalars(select(IncidentCase)).all()}

    items = []
    for a in actions:
        c = cases.get(a.case_id)
        remaining_s = int((a.due_utc - now_utc).total_seconds()) if a.due_utc else None
        items.append(
            {
                "id": a.id,
                "action_code": a.action_code,
                "case_id": a.case_id,
                "case_code": c.case_code if c else None,
                "case_status": c.status if c else None,
                "case_escalated": c.escalated if c else False,
                "approval_level": c.approval_level if c else 0,
                "ack_status": c.ack_status if c else None,
                "ack_due_local": to_plant_local_iso(c.ack_due_utc, tz) if c else None,
                "domain": a.domain,
                "title": a.title,
                "description": a.description,
                "owner_role": a.owner_role,
                "owner_name": a.owner_name,
                "requires_approval": a.requires_approval,
                "restricted_action_type": a.restricted_action_type,
                "status": a.status,
                "retry_count": a.retry_count,
                "due_local": to_plant_local_iso(a.due_utc, tz),
                "remaining_s": remaining_s,
                "evidence_ids": a.evidence_ids,
                "notes": a.notes,
            }
        )

    pending_approvals = [
        {
            "id": ap.id,
            "case_id": ap.case_id,
            "case_code": cases[ap.case_id].case_code if ap.case_id in cases else None,
            "level": ap.level,
            "action_scope": ap.action_scope,
            "restricted_action_type": ap.restricted_action_type,
            "required_roles": ap.required_roles,
            "due_local": to_plant_local_iso(ap.due_utc, tz),
            "remaining_s": int((ap.due_utc - now_utc).total_seconds()) if ap.due_utc else None,
        }
        for ap in approvals
    ]

    return {"sim_time_local": to_plant_local_iso(now_utc, tz), "actions": items, "pending_approvals": pending_approvals}


@router.post("/slas/check")
def check_slas_endpoint(db: Session = Depends(get_db)) -> dict[str, Any]:
    escalated = check_and_escalate_slas(db, _sim_now(db))
    return {"escalated": escalated}
