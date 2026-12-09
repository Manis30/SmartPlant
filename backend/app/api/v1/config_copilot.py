from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_edit_config, resolve_actor
from app.core.time_utils import to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import (
    AssetDependency,
    CopilotMessage,
    CopilotSession,
    IncidentCase,
    MeterBoundary,
    Plant,
    RuleThreshold,
)
from app.schemas.api import (
    CopilotChatRequest,
    MeterBoundaryUpdateRequest,
    PriorityWeightsRequest,
    ThresholdUpdateRequest,
)
from app.services.domo_client import domo_client
from app.services.recovery_coordinator import log_audit

router = APIRouter()


@router.get("/config")
def get_plant_config(db: Session = Depends(get_db)) -> dict[str, Any]:
    plant = db.get(Plant, "PL-01")
    thresholds = db.scalars(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01").order_by(RuleThreshold.category, RuleThreshold.key)).all()
    deps = db.scalars(select(AssetDependency).where(AssetDependency.plant_id == "PL-01")).all()
    boundaries = db.scalars(select(MeterBoundary).where(MeterBoundary.plant_id == "PL-01")).all()
    return {
        "plant": {
            "id": plant.id,
            "name": plant.name,
            "manufacturing_type": plant.manufacturing_type,
            "timezone": plant.timezone,
            "config_version": plant.config_version,
            "priority_weights": plant.priority_weights,
        }
        if plant
        else None,
        "thresholds": [
            {
                "key": t.key,
                "category": t.category,
                "value_num": t.value_num,
                "value_text": t.value_text,
                "unit": t.unit,
                "description": t.description,
                "config_version": t.config_version,
            }
            for t in thresholds
        ],
        "dependencies": [
            {
                "id": d.id,
                "upstream_asset_id": d.upstream_asset_id,
                "downstream_asset_id": d.downstream_asset_id,
                "downstream_line_id": d.downstream_line_id,
                "dependency_type": d.dependency_type,
                "criticality": d.criticality,
            }
            for d in deps
        ],
        "meter_boundaries": [
            {
                "id": m.id,
                "meter_code": m.meter_code,
                "asset_id": m.asset_id,
                "line_id": m.line_id,
                "boundary_type": m.boundary_type,
                "supports_idle_calc": m.supports_idle_calc,
                "supports_mv": m.supports_mv,
                "notes": m.notes,
            }
            for m in boundaries
        ],
    }


@router.put("/config/thresholds")
def update_threshold(
    body: ThresholdUpdateRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role)
    row = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == body.key))
    if not row:
        raise HTTPException(status_code=404, detail=f"Threshold '{body.key}' not found")
    plant = db.get(Plant, "PL-01")
    if plant:
        plant.config_version += 1
    if body.value_num is not None:
        row.value_num = body.value_num
    if body.value_text is not None:
        row.value_text = body.value_text
    row.config_version = plant.config_version if plant else row.config_version + 1
    row.updated_by = actor.role
    row.updated_at_utc = utcnow()
    log_audit(
        db,
        plant_id="PL-01",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="config",
        message=f"Updated threshold '{body.key}' -> num={body.value_num}, text={body.value_text} (v{row.config_version})",
    )
    db.commit()
    return {"key": row.key, "value_num": row.value_num, "value_text": row.value_text, "config_version": row.config_version}


@router.put("/config/priority-weights")
def update_priority_weights(
    body: PriorityWeightsRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role)
    plant = db.get(Plant, "PL-01")
    if not plant:
        raise HTTPException(status_code=404, detail="Plant not found")
    plant.priority_weights = body.model_dump()
    plant.config_version += 1
    log_audit(
        db,
        plant_id="PL-01",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="config",
        message=f"Updated priority ranking weights (v{plant.config_version})",
    )
    db.commit()
    return {"config_version": plant.config_version, "priority_weights": plant.priority_weights}


@router.put("/config/meter-boundaries/{boundary_id}")
def update_meter_boundary(
    boundary_id: str,
    body: MeterBoundaryUpdateRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role)
    mb = db.get(MeterBoundary, boundary_id)
    if not mb:
        raise HTTPException(status_code=404, detail="Meter boundary not found")
    mb.supports_idle_calc = body.supports_idle_calc
    mb.supports_mv = body.supports_mv
    db.commit()
    return {"id": mb.id, "supports_idle_calc": mb.supports_idle_calc, "supports_mv": mb.supports_mv}


@router.post("/copilot/chat")
def copilot_chat(
    body: CopilotChatRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Optional advisory Q&A grounded in persisted synthetic incident/plant state with deterministic fallback."""
    plant = db.get(Plant, "PL-01")
    tz = plant.timezone if plant else "Asia/Kolkata"
    if body.session_id:
        session = db.get(CopilotSession, body.session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Copilot session not found")
    else:
        session = CopilotSession(
            id=str(uuid.uuid4()),
            plant_id="PL-01",
            case_id=body.case_id,
            actor_role=actor.role,
            title=body.message[:80],
        )
        db.add(session)
        db.flush()

    case = db.get(IncidentCase, body.case_id) if body.case_id else db.scalar(
        select(IncidentCase).where(IncidentCase.status != "Closed").order_by(desc(IncidentCase.priority_score))
    )
    open_cases = db.scalars(select(IncidentCase).where(IncidentCase.status != "Closed")).all()

    ctx = {
        "question": body.message,
        "open_case_count": len(open_cases),
        "focus_case": {
            "case_code": case.case_code,
            "title": case.title,
            "status": case.status,
            "priority": case.priority_rank_label,
            "priority_score": case.priority_score,
            "affected_lines": case.affected_lines,
            "equipment_recovered": case.equipment_recovered,
            "production_recovered": case.production_recovered,
            "next_investigation": case.next_investigation,
            "business_impact": case.business_impact,
        }
        if case
        else None,
    }
    fallback = (
        f"[Deterministic Advisory] Open cases: {len(open_cases)}. "
        + (
            f"Focus {case.case_code} ({case.status}, {case.priority_rank_label} {case.priority_score}/100): "
            f"{case.cause}. Affected lines: {', '.join(case.affected_lines or []) or 'none'}. "
            f"Equipment recovered: {case.equipment_recovered}; Production recovered: {case.production_recovered}."
            if case
            else "No active incidents."
        )
    )
    nar = domo_client.generate_advisory_text(
        purpose="Operator Q&A explanation",
        system_prompt="You are SmartPlant AI's advisory copilot. Answer strictly from the provided synthetic context. Never claim live PLC writes or unverified ROI.",
        evidence_context=ctx,
        fallback_text=fallback,
    )

    last_seq = db.scalar(
        select(CopilotMessage.seq)
        .where(CopilotMessage.session_id == session.id)
        .order_by(desc(CopilotMessage.seq))
        .limit(1)
    ) or 0

    db.add(
        CopilotMessage(
            id=str(uuid.uuid4()),
            session_id=session.id,
            seq=last_seq + 1,
            role="user",
            content=body.message,
            source="user",
        )
    )
    db.add(
        CopilotMessage(
            id=str(uuid.uuid4()),
            session_id=session.id,
            seq=last_seq + 2,
            role="assistant",
            content=nar.text,
            source=nar.source,
            citations=[case.case_code] if case else [],
        )
    )
    session.updated_at_utc = utcnow()
    db.commit()

    return {
        "session_id": session.id,
        "answer": nar.text,
        "source": nar.source,
        "model_id": nar.model_id,
        "citations": [case.case_code] if case else [],
        "created_at_local": to_plant_local_iso(utcnow(), tz),
    }


@router.get("/copilot/sessions")
def list_copilot_sessions(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    sessions = db.scalars(select(CopilotSession).order_by(desc(CopilotSession.updated_at_utc)).limit(20)).all()
    out = []
    for s in sessions:
        msgs = db.scalars(
            select(CopilotMessage).where(CopilotMessage.session_id == s.id).order_by(CopilotMessage.seq)
        ).all()
        out.append(
            {
                "id": s.id,
                "title": s.title,
                "case_id": s.case_id,
                "actor_role": s.actor_role,
                "messages": [
                    {"seq": m.seq, "role": m.role, "content": m.content, "source": m.source, "citations": m.citations}
                    for m in msgs
                ],
            }
        )
    return out
