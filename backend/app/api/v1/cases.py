from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, canonical_role, resolve_actor, resolve_plant_id
from app.core.time_utils import to_plant_local_iso
from app.db.session import get_db
from app.models import ActionCommitment, ApprovalRecord, IncidentCase, Plant, WorkAction
from app.schemas.api import ActionUpdateRequest, ApprovalDecisionRequest, CommitmentUpdateRequest
from app.services.agent_observability import get_agent_execution_trace
from app.services.impact_ledger import recalculate_case_impact_ledger, serialize_case_impact_ledger
from app.services.recovery_coordinator import (
    acknowledge_case,
    check_and_escalate_slas,
    decide_approval,
    record_work_action,
    run_recovery_verification,
)
from app.services.serializers import serialize_case_detail, serialize_case_summary
from app.services.structured_planner import review_case_plan
from app.services.plant_clock import plant_now_utc

router = APIRouter()


def _sim_now(db: Session, plant_id: str = "PL-01"):
    return plant_now_utc(db, plant_id)


@router.get("/cases")
def list_cases(
    status: str | None = None,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    tz = plant.timezone
    stmt = select(IncidentCase).where(IncidentCase.plant_id == plant_id)
    if status:
        stmt = stmt.where(IncidentCase.status == status)
    rows = db.scalars(stmt.order_by(desc(IncidentCase.priority_score), desc(IncidentCase.opened_at_utc))).all()
    return [serialize_case_summary(c, tz, plant.currency_code, plant.currency_symbol) for c in rows]


@router.get("/cases/{case_id}")
def get_case(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    case = db.get(IncidentCase, case_id)
    if not case:
        case = db.scalar(
            select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.case_code == case_id)
        )
    if not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Case not found for plant")
    plant = db.get(Plant, case.plant_id)
    tz = plant.timezone if plant else "Asia/Kolkata"
    return serialize_case_detail(db, case, tz)


@router.post("/cases/{case_id}/plan-review")
def review_case_action_plan_endpoint(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Run a case-bound structured plan review; actions, approvals, and dependencies remain untouched."""
    if actor.role not in {"Workforce Coordinator", "Production Line Supervisor", "Plant Manager"}:
        raise HTTPException(status_code=403, detail="A plant operations role is required to request a plan review.")
    case = db.get(IncidentCase, case_id)
    if not case:
        case = db.scalar(select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.case_code == case_id))
    if not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Case not found for selected plant.")
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail="Plant not found.")
    return review_case_plan(
        db,
        case=case,
        actor_role=actor.role,
        actor_name=actor.actor_name,
    )


@router.get("/cases/{case_id}/impact-ledger")
def get_case_impact_ledger(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Idempotently compute and return the operational impact ledger for a single case."""
    case = db.get(IncidentCase, case_id)
    if not case:
        case = db.scalar(
            select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.case_code == case_id)
        )
    if not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Case not found for plant")
    plant = db.get(Plant, case.plant_id)
    tz = plant.timezone if plant else "Asia/Kolkata"
    currency = plant.currency_code if plant else "INR"
    entries = recalculate_case_impact_ledger(db, case=case, now_utc=_sim_now(db, plant_id))
    db.commit()
    return {
        "plant_id": case.plant_id,
        "case_id": case.id,
        "case_code": case.case_code,
        "impact_ledger": serialize_case_impact_ledger(entries, tz, currency),
    }


@router.post("/cases/{case_id}/ack")
def ack_case_endpoint(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        case = acknowledge_case(db, case_id, actor, _sim_now(db, plant_id), plant_id=plant_id)
        plant = db.get(Plant, case.plant_id)
        return serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/cases/{case_id}/approve")
def approve_case_endpoint(
    case_id: str,
    body: ApprovalDecisionRequest,
    plant_id: str = Depends(resolve_plant_id),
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
            now_utc=_sim_now(db, plant_id),
            plant_id=plant_id,
            approval_id=body.approval_id,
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
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    act = db.get(WorkAction, action_id)
    case = db.get(IncidentCase, case_id)
    if not act or not case or act.case_id != case_id or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Work action not found for case")
    try:
        record_work_action(
            db,
            action_id=action_id,
            operation=body.operation,
            note=body.note,
            actor=actor,
            now_utc=_sim_now(db, plant_id),
            evidence_desc=body.evidence_desc,
            plant_id=plant_id,
        )
        plant = db.get(Plant, case.plant_id)
        return serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cases/{case_id}/commitments")
def list_case_commitments(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    case = db.get(IncidentCase, case_id)
    if not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Case not found for plant")
    commitments = db.scalars(
        select(ActionCommitment)
        .where(ActionCommitment.case_id == case.id)
        .order_by(ActionCommitment.created_at_utc)
    ).all()
    return [
        {
            "id": item.id,
            "work_action_id": item.work_action_id,
            "owner_role": canonical_role(item.owner_role) or item.owner_role,
            "owner_name": item.owner_name,
            "requested_due_utc": item.requested_due_utc.isoformat() if item.requested_due_utc else None,
            "due_utc": item.due_utc.isoformat() if item.due_utc else None,
            "status": item.status,
            "last_chased_at_utc": item.last_chased_at_utc.isoformat() if item.last_chased_at_utc else None,
            "chase_count": item.chase_count,
            "completion_evidence": item.completion_evidence,
        }
        for item in commitments
    ]


@router.patch("/cases/{case_id}/commitments/{commitment_id}")
def update_case_commitment(
    case_id: str,
    commitment_id: str,
    body: CommitmentUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    case = db.get(IncidentCase, case_id)
    item = db.get(ActionCommitment, commitment_id)
    if not case or case.plant_id != plant_id or not item or item.case_id != case.id:
        raise HTTPException(status_code=404, detail="Commitment not found for case")
    if actor.role not in {canonical_role(item.owner_role) or item.owner_role, "Production Line Supervisor", "Plant Manager"}:
        raise HTTPException(status_code=403, detail="Commitment owner or plant manager role required")
    now = _sim_now(db, plant_id)
    if body.operation == "accept":
        if item.status not in {"Requested", "Overdue"}:
            raise HTTPException(status_code=409, detail=f"Commitment is {item.status}")
        item.status = "Committed"
        if body.due_utc:
            item.due_utc = body.due_utc
            action_row = db.get(WorkAction, item.work_action_id)
            if action_row:
                action_row.due_utc = body.due_utc
    elif body.operation == "reschedule":
        if item.status not in {"Requested", "Committed", "Overdue"} or not body.due_utc:
            raise HTTPException(status_code=400, detail="A new due_utc is required for an active commitment")
        item.due_utc = body.due_utc
        action_row = db.get(WorkAction, item.work_action_id)
        if action_row:
            action_row.due_utc = body.due_utc
        item.status = "Committed"
    else:
        if item.status not in {"Committed", "Overdue"} or not body.evidence:
            raise HTTPException(status_code=400, detail="Completion requires an active commitment and evidence")
        try:
            record_work_action(
                db,
                action_id=item.work_action_id,
                operation="complete",
                note=body.evidence,
                evidence_desc=body.evidence,
                actor=actor,
                now_utc=now,
                plant_id=plant_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"id": item.id, "case_id": case.id, "work_action_id": item.work_action_id, "status": "Completed"}
    item.updated_at_utc = now
    db.commit()
    return {
        "id": item.id,
        "case_id": item.case_id,
        "work_action_id": item.work_action_id,
        "status": item.status,
        "due_utc": item.due_utc.isoformat() if item.due_utc else None,
        "completion_evidence": item.completion_evidence,
    }


@router.post("/cases/{case_id}/verify")
def verify_case_endpoint(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        res = run_recovery_verification(db, case_id=case_id, now_utc=_sim_now(db, plant_id), actor=actor, plant_id=plant_id)
        case = db.get(IncidentCase, case_id)
        if not case:
            raise HTTPException(status_code=404, detail="Case not found")
        plant = db.get(Plant, case.plant_id)
        return {"verification": res, "case": serialize_case_detail(db, case, plant.timezone if plant else "Asia/Kolkata")}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/actions/queue")
def action_queue(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    tz = plant.timezone
    now_utc = plant_now_utc(db, plant_id)

    cases = {c.id: c for c in db.scalars(select(IncidentCase).where(IncidentCase.plant_id == plant_id)).all()}
    case_ids = set(cases.keys())
    actions = (
        db.scalars(
            select(WorkAction).where(WorkAction.case_id.in_(case_ids)).order_by(desc(WorkAction.created_at_utc))
        ).all()
        if case_ids
        else []
    )
    approvals = (
        db.scalars(
            select(ApprovalRecord).where(ApprovalRecord.case_id.in_(case_ids), ApprovalRecord.status == "Pending")
        ).all()
        if case_ids
        else []
    )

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
                "owner_role": canonical_role(a.owner_role) or a.owner_role,
                "owner_name": a.owner_name,
                "requires_approval": a.requires_approval,
                "restricted_action_type": a.restricted_action_type,
                "status": a.status,
                "expected_benefit": a.expected_benefit,
                "risks_constraints": a.risks_constraints,
                "confidence": a.confidence,
                "auto_executed": a.auto_executed,
                "retry_count": a.retry_count,
                "due_local": to_plant_local_iso(a.due_utc, tz),
                "remaining_s": remaining_s,
                "overdue": remaining_s is not None and remaining_s < 0 and a.status in ("Assigned", "In Progress", "Pending Approval"),
                "evidence_ids": a.evidence_ids,
                "notes": a.notes,
            }
        )

    pending_approvals = [
        {
            "id": ap.id,
            "case_id": ap.case_id,
            "action_id": ap.action_id,
            "case_code": cases[ap.case_id].case_code if ap.case_id in cases else None,
            "level": ap.level,
            "action_scope": ap.action_scope,
            "restricted_action_type": ap.restricted_action_type,
            "required_roles": [canonical_role(role) or role for role in (ap.required_roles or [])],
            "due_local": to_plant_local_iso(ap.due_utc, tz),
            "remaining_s": int((ap.due_utc - now_utc).total_seconds()) if ap.due_utc else None,
            "overdue": ap.due_utc is not None and (ap.due_utc - now_utc).total_seconds() < 0,
        }
        for ap in approvals
    ]

    return {
        "plant_id": plant_id,
        "sim_time_local": to_plant_local_iso(now_utc, tz),
        "actions": items,
        "pending_approvals": pending_approvals,
    }


@router.post("/slas/check")
def check_slas_endpoint(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    escalated = check_and_escalate_slas(db, _sim_now(db, plant_id), plant_id=plant_id)
    return {"plant_id": plant_id, "escalated": escalated}


@router.get("/agent-runs")
def list_agent_runs_endpoint(
    case_id: str | None = Query(default=None),
    source_event_id: str | None = Query(default=None),
    agent_name: str | None = Query(default=None),
    status: Literal["succeeded", "partial", "failed"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        return get_agent_execution_trace(
            db,
            plant_id=plant_id,
            case_id=case_id,
            source_event_id=source_event_id,
            agent_name=agent_name,
            status=status,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/cases/{case_id}/agent-trace")
def get_case_agent_trace_endpoint(
    case_id: str,
    agent_name: str | None = Query(default=None),
    status: Literal["succeeded", "partial", "failed"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        return get_agent_execution_trace(
            db,
            plant_id=plant_id,
            case_id=case_id,
            agent_name=agent_name,
            status=status,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
