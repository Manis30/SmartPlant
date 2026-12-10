from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_edit_config, resolve_actor, resolve_plant_id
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
from app.services.agent_observability import record_agent_run, record_failed_agent_run_isolated
from app.services.domo_client import domo_client
from app.services.recovery_coordinator import log_audit

router = APIRouter()


@router.get("/config")
def get_plant_config(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    thresholds = db.scalars(
        select(RuleThreshold).where(RuleThreshold.plant_id == plant_id).order_by(RuleThreshold.category, RuleThreshold.key)
    ).all()
    deps = db.scalars(select(AssetDependency).where(AssetDependency.plant_id == plant_id)).all()
    boundaries = db.scalars(select(MeterBoundary).where(MeterBoundary.plant_id == plant_id)).all()
    return {
        "plant": {
            "id": plant.id,
            "name": plant.name,
            "manufacturing_type": plant.manufacturing_type,
            "timezone": plant.timezone,
            "currency_code": plant.currency_code,
            "currency_symbol": plant.currency_symbol,
            "unit_system": plant.unit_system,
            "overtime_hourly_rate": plant.overtime_hourly_rate,
            "config_version": plant.config_version,
            "priority_weights": plant.priority_weights,
        },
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
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role)
    row = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == plant_id, RuleThreshold.key == body.key))
    if not row:
        raise HTTPException(status_code=404, detail=f"Threshold '{body.key}' not found for {plant_id}")
    plant = db.get(Plant, plant_id)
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
        plant_id=plant_id,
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
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role)
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail="Plant not found")
    plant.priority_weights = body.model_dump()
    plant.config_version += 1
    log_audit(
        db,
        plant_id=plant_id,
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
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role)
    mb = db.get(MeterBoundary, boundary_id)
    if not mb or mb.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Meter boundary not found for plant")
    mb.supports_idle_calc = body.supports_idle_calc
    mb.supports_mv = body.supports_mv
    db.commit()
    return {"id": mb.id, "supports_idle_calc": mb.supports_idle_calc, "supports_mv": mb.supports_mv}


@router.post("/copilot/chat")
def copilot_chat(
    body: CopilotChatRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Optional advisory Q&A grounded in persisted synthetic incident/plant state with deterministic fallback."""
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    tz = plant.timezone
    case = None
    if body.case_id:
        case = db.get(IncidentCase, body.case_id)
        if not case or case.plant_id != plant_id:
            raise HTTPException(status_code=404, detail="Case not found for plant")
    else:
        case = db.scalar(
            select(IncidentCase)
            .where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed")
            .order_by(desc(IncidentCase.priority_score))
        )

    if body.session_id:
        session = db.get(CopilotSession, body.session_id)
        if not session or session.plant_id != plant_id:
            raise HTTPException(status_code=404, detail="Copilot session not found")
    else:
        session = CopilotSession(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            case_id=body.case_id,
            actor_role=actor.role,
            title=body.message[:80],
        )
        db.add(session)
        db.flush()

    open_cases = db.scalars(
        select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed")
    ).all()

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
    run_started_utc = utcnow()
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
    try:
        nar = domo_client.generate_advisory_text(
            purpose="Operator Q&A explanation",
            system_prompt="You are SmartPlant AI's advisory copilot. Answer strictly from the provided synthetic context. Never claim live PLC writes or unverified ROI.",
            evidence_context=ctx,
            fallback_text=fallback,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="CopilotAgent",
            trigger_kind="copilot_chat",
            started_at_utc=run_started_utc,
            case_id=case.id if case else None,
            exc=exc,
            summary="Unhandled error during copilot advisory generation.",
        )
        raise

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
    has_model_error = bool(nar.fallback_used and nar.failure_category and nar.failure_category != "domo_not_configured")
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="CopilotAgent",
        trigger_kind="copilot_chat",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="partial" if has_model_error else "succeeded",
        case_id=case.id if case else None,
        decision_mode="model_advisory_with_fallback" if nar.source == "domo_ai" else "deterministic",
        model_used=(nar.source == "domo_ai"),
        model_provider=nar.model_provider,
        model_id=nar.model_id,
        model_version=nar.model_version,
        evidence_ids=[case.case_code] if case else [],
        failure_category=nar.failure_category if has_model_error else None,
        retry_count=max(0, nar.attempts - 1),
        retry_or_fallback_outcome="deterministic_fallback_used" if nar.fallback_used else "model_succeeded",
        summary=f"Copilot response generated via {nar.source}.",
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
def list_copilot_sessions(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    sessions = db.scalars(
        select(CopilotSession)
        .where(CopilotSession.plant_id == plant_id)
        .order_by(desc(CopilotSession.updated_at_utc))
        .limit(20)
    ).all()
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
