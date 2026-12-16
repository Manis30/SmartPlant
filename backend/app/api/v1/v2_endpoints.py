"""SmartPlant AI v2 additive versioned API endpoints (knowledge, compliance, baselines, autonomy, export, briefs, pilot)."""
from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.agentic.autonomy import (
    evaluate_promotion_eligibility,
    set_kill_switch,
    set_policy_autonomy_mode,
)
from app.agentic.skills import skill_registry
from app.core.security import ActorContext, assert_can_edit_config, resolve_actor, resolve_plant_id
from app.core.time_utils import utcnow
from app.db.session import get_db
from app.models import (
    ActionTrackRecord,
    AgentRunStep,
    AuditEvent,
    AutonomyKillSwitch,
    ComplianceRule,
    IncidentCase,
    PlantActionPolicy,
    ShadowDecision,
)
from app.services.compliance_service import (
    SUPPORT_NOT_CERTIFY_NOTICE,
    install_compliance_pack,
    upsert_and_review_compliance_rule,
)
from app.services.config_service import get_plant
from app.services.energy_intelligence import calculate_scope2_emissions, fit_energy_baseline_model
from app.services.impact_ledger import export_plant_impact_ledger
from app.services.knowledge_retrieval import PdfExtractionError, ingest_knowledge_document, search_knowledge_chunks
from app.services.pilot_report import generate_30d_pilot_report
from app.services.proactive_workflows import generate_daily_brief, generate_weekly_plan
from app.services.utilities_condition import compute_asset_condition

router = APIRouter()


class KnowledgeDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_code: str = Field(..., min_length=2, max_length=64)
    domain: Literal["energy", "utilities", "workforce", "ehs"]
    title: str = Field(..., min_length=3, max_length=200)
    content: str = Field(default="", max_length=100_000)
    source_reference: str = Field(..., min_length=3, max_length=240)
    effective_from_utc: datetime
    effective_to_utc: datetime | None = None
    doc_format: Literal["text", "markdown", "pdf_text", "pdf"] = "markdown"
    doc_type: str = Field(default="sop", min_length=2, max_length=48)
    review_status: Literal["reviewed", "draft"] = "reviewed"
    asset_ids: list[str] = Field(default_factory=list, max_length=24)
    pdf_base64: str | None = Field(default=None, max_length=4_000_000)


class ComplianceRuleReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pack: Literal["india", "eu", "custom"]
    category: Literal[
        "working_hours", "rest_period", "overtime_cap", "permit_required_for",
        "inspection_interval", "certification_validity", "reporting_deadline",
        "energy_audit_interval", "emissions_factor",
    ]
    scope: str = Field(default="plant", min_length=2, max_length=64)
    title: str = Field(..., min_length=3, max_length=200)
    parameters: dict[str, Any] = Field(..., min_length=1)
    source_ref: str = Field(..., min_length=3, max_length=240)
    effective_from_utc: datetime
    effective_to_utc: datetime | None = None
    source_document_text: str | None = None


class BaselineFitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: str | None = Field(default=None, max_length=32)
    asset_id: str | None = Field(default=None, max_length=32)
    drivers: list[str] = Field(default_factory=lambda: ["production_units", "operating_hours"], min_length=1, max_length=4)
    samples: list[dict[str, float]] = Field(..., min_length=1, max_length=500)
    min_r_squared: float = Field(default=0.55, ge=0.0, le=0.99)
    max_cv_rmse_pct: float = Field(default=35.0, ge=1.0, le=100.0)


class Scope2Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kwh: float = Field(..., ge=0.0)


class AutonomyModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    autonomy_mode: Literal["shadow", "supervised", "auto"]
    reason: str = Field(..., min_length=4, max_length=500)


class KillSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_type: Literal["plant", "domain", "action_kind"]
    scope_value: str = Field(default="*", min_length=1, max_length=64)
    halted: bool = True
    reason: str = Field(..., min_length=4, max_length=500)


@router.get("/cases/{case_id}/graph-steps")
def list_case_graph_steps(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if not case:
        raise HTTPException(status_code=404, detail="Case not found within plant scope.")
    steps = db.scalars(
        select(AgentRunStep)
        .where(AgentRunStep.plant_id == plant_id, AgentRunStep.case_id == case_id)
        .order_by(AgentRunStep.step_seq)
        .limit(200)
    ).all()
    return {
        "case_id": case_id,
        "plant_id": plant_id,
        "steps": [
            {
                "id": s.id,
                "node_name": s.node_name,
                "step_seq": s.step_seq,
                "status": s.status,
                "tool_calls_count": s.tool_calls_count,
                "tokens_used": s.tokens_used,
                "latency_ms": s.latency_ms,
                "summary": s.summary,
                "details": s.details,
                "started_at_utc": s.started_at_utc.isoformat(),
                "ended_at_utc": s.ended_at_utc.isoformat(),
            }
            for s in steps
        ],
    }


@router.post("/knowledge/documents")
def upload_knowledge_document(
    body: KnowledgeDocumentRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    import base64

    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    plant = get_plant(db, plant_id)
    raw_pdf: bytes | None = None
    if body.pdf_base64:
        try:
            raw_pdf = base64.b64decode(body.pdf_base64, validate=True)
        except Exception as exc:
            raise HTTPException(422, detail="Invalid base64 encoding for pdf_base64.") from exc
    if body.doc_format != "pdf" and len(body.content.strip()) < 10:
        raise HTTPException(422, detail="Document content must be at least 10 characters.")
    try:
        doc = ingest_knowledge_document(
            db,
            plant_id=plant_id,
            document_code=body.document_code,
            domain=body.domain,
            title=body.title,
            content=body.content,
            source_reference=body.source_reference,
            effective_from_utc=body.effective_from_utc,
            effective_to_utc=body.effective_to_utc,
            doc_format=body.doc_format,
            doc_type=body.doc_type,
            review_status=body.review_status,
            asset_ids=body.asset_ids,
            raw_pdf_bytes=raw_pdf,
            is_synthetic=plant.is_synthetic,
            created_by_role=actor.role,
            created_by_name=actor.actor_name,
        )
    except (PdfExtractionError, ValueError) as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    db.commit()
    return {
        "id": doc.id,
        "plant_id": doc.plant_id,
        "document_code": doc.document_code,
        "version": doc.version,
        "domain": doc.domain,
        "doc_type": body.doc_type,
        "untrusted_data": True,
        "is_synthetic": doc.is_synthetic,
    }


@router.get("/knowledge/search")
def query_knowledge_documents(
    query: str = Query(..., min_length=2, max_length=240),
    domain: str | None = Query(default=None),
    asset_id: str | None = Query(default=None),
    k: int = Query(default=5, ge=1, le=10),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    hits = search_knowledge_chunks(
        db,
        plant_id=plant_id,
        query=query,
        doc_types=[domain] if domain else None,
        asset_id=asset_id,
        is_synthetic=plant.is_synthetic,
        limit=k,
    )
    return {"plant_id": plant_id, "query": query, "untrusted_data": True, "hits": hits}


@router.post("/compliance/packs/{pack}/install")
def install_plant_compliance_pack(
    pack: Literal["india", "eu"],
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    rows = install_compliance_pack(db, plant_id=plant_id, pack=pack, actor=actor)
    db.commit()
    return {
        "plant_id": plant_id,
        "pack": pack,
        "support_statement": SUPPORT_NOT_CERTIFY_NOTICE,
        "rules": [{"rule_code": r.rule_code, "category": r.category, "status": r.status, "parameters": r.parameters} for r in rows],
    }


@router.get("/compliance/rules")
def list_plant_compliance_rules(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    rows = db.scalars(
        select(ComplianceRule).where(ComplianceRule.plant_id == plant_id).order_by(ComplianceRule.pack, ComplianceRule.rule_code)
    ).all()
    return {
        "plant_id": plant_id,
        "support_statement": SUPPORT_NOT_CERTIFY_NOTICE,
        "rules": [
            {
                "id": r.id,
                "rule_code": r.rule_code,
                "pack": r.pack,
                "category": r.category,
                "scope": r.scope,
                "title": r.title,
                "parameters": r.parameters,
                "source_ref": r.source_ref,
                "status": r.status,
                "reviewed_by_role": r.reviewed_by_role,
                "reviewed_at_utc": r.reviewed_at_utc.isoformat() if r.reviewed_at_utc else None,
                "is_synthetic": r.is_synthetic,
            }
            for r in rows
        ],
    }


@router.post("/compliance/rules/{rule_code}/review")
def review_plant_compliance_rule(
    rule_code: str,
    body: ComplianceRuleReviewRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        row = upsert_and_review_compliance_rule(
            db,
            plant_id=plant_id,
            rule_code=rule_code,
            pack=body.pack,
            category=body.category,
            scope=body.scope,
            title=body.title,
            parameters=body.parameters,
            source_ref=body.source_ref,
            effective_from_utc=body.effective_from_utc,
            effective_to_utc=body.effective_to_utc,
            source_document_text=body.source_document_text,
            actor=actor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {
        "rule_code": row.rule_code,
        "status": row.status,
        "source_ref": row.source_ref,
        "reviewed_by_role": row.reviewed_by_role,
        "support_statement": SUPPORT_NOT_CERTIFY_NOTICE,
    }


@router.post("/energy/baseline-models/fit")
def fit_plant_energy_baseline(
    body: BaselineFitRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    model = fit_energy_baseline_model(
        db,
        plant_id=plant_id,
        line_id=body.line_id,
        asset_id=body.asset_id,
        samples=body.samples,
        drivers=tuple(body.drivers),
        min_r_squared=body.min_r_squared,
        max_cv_rmse_pct=body.max_cv_rmse_pct,
    )
    db.commit()
    return {
        "id": model.id,
        "plant_id": model.plant_id,
        "line_id": model.line_id,
        "is_valid": model.is_valid,
        "r_squared": model.r_squared,
        "rmse": model.rmse,
        "cv_rmse_pct": model.cv_rmse_pct,
        "sample_count": model.sample_count,
        "rejection_reason": model.rejection_reason,
    }


@router.post("/energy/scope2")
def calculate_plant_scope2(
    body: Scope2Request,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return calculate_scope2_emissions(db, plant_id=plant_id, kwh=body.kwh)


@router.post("/utilities/assets/{asset_id}/condition")
def evaluate_asset_condition_endpoint(
    asset_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        rec = compute_asset_condition(db, plant_id=plant_id, asset_id=asset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    db.commit()
    return {
        "id": rec.id,
        "asset_id": rec.asset_id,
        "asset_class": rec.asset_class,
        "health_index": rec.health_index,
        "method": rec.method,
        "calibrated_rul": rec.calibrated_rul,
        "heuristic_hours_to_threshold": rec.heuristic_hours_to_threshold,
        "uncertainty_band_hours": [rec.uncertainty_low_hours, rec.uncertainty_high_hours],
        "features": rec.features,
        "evidence_ids": rec.evidence_ids,
        "is_synthetic": rec.is_synthetic,
    }


@router.get("/autonomy/console")
def get_autonomy_console(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    policies = db.scalars(
        select(PlantActionPolicy)
        .where(PlantActionPolicy.plant_id == plant_id, PlantActionPolicy.is_current.is_(True))
        .order_by(PlantActionPolicy.action_kind)
    ).all()
    switches = db.scalars(
        select(AutonomyKillSwitch).where(AutonomyKillSwitch.plant_id == plant_id).order_by(AutonomyKillSwitch.scope_type)
    ).all()
    tracks = db.scalars(select(ActionTrackRecord).where(ActionTrackRecord.plant_id == plant_id)).all()
    recent_shadows = db.scalars(
        select(ShadowDecision)
        .where(ShadowDecision.plant_id == plant_id)
        .order_by(desc(ShadowDecision.created_at_utc))
        .limit(25)
    ).all()
    return {
        "plant_id": plant_id,
        "policies": [
            {
                "action_kind": p.action_kind,
                "tier": p.tier,
                "autonomy_mode": p.autonomy_mode,
                "version": p.version,
                "promotion_check": evaluate_promotion_eligibility(db, plant_id=plant_id, action_kind=p.action_kind),
            }
            for p in policies
        ],
        "kill_switches": [
            {"scope_type": s.scope_type, "scope_value": s.scope_value, "halted": s.halted, "reason": s.reason}
            for s in switches
        ],
        "track_records": [
            {
                "agent_name": t.agent_name,
                "action_kind": t.action_kind,
                "proposals": t.proposals_count,
                "approvals": t.approvals_count,
                "rejections": t.rejections_count,
                "executions": t.executions_count,
                "verified_successes": t.verified_successes_count,
                "verified_failures": t.verified_failures_count,
                "safety_violations": t.safety_violations_count,
            }
            for t in tracks
        ],
        "recent_shadow_decisions": [
            {
                "id": sh.id,
                "case_id": sh.case_id,
                "action_kind": sh.action_kind,
                "human_decision": sh.human_decision,
                "matched_human": sh.matched_human,
                "safety_violation": sh.safety_violation,
            }
            for sh in recent_shadows
        ],
    }


@router.post("/autonomy/policies/{action_kind}/mode")
def update_autonomy_mode_endpoint(
    action_kind: str,
    body: AutonomyModeRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        policy = set_policy_autonomy_mode(
            db,
            plant_id=plant_id,
            action_kind=action_kind,
            target_mode=body.autonomy_mode,
            reason=body.reason,
            actor=actor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {"action_kind": policy.action_kind, "autonomy_mode": policy.autonomy_mode, "version": policy.version}


@router.post("/autonomy/kill-switch")
def toggle_autonomy_kill_switch(
    body: KillSwitchRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    rec = set_kill_switch(
        db,
        plant_id=plant_id,
        scope_type=body.scope_type,
        scope_value=body.scope_value,
        halted=body.halted,
        reason=body.reason,
        actor=actor,
    )
    db.commit()
    return {"scope_type": rec.scope_type, "scope_value": rec.scope_value, "halted": rec.halted, "reason": rec.reason}


@router.get("/impact-ledger/export")
def export_impact_ledger_endpoint(
    format: Literal["json", "csv"] = Query(default="json"),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> Any:
    media_type, payload = export_plant_impact_ledger(db, plant_id=plant_id, fmt=format)
    if media_type == "text/csv":
        return Response(content=str(payload), media_type="text/csv")
    return payload


@router.get("/briefs/daily")
def get_or_create_daily_brief(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    brief = generate_daily_brief(db, plant=plant, now_utc=utcnow())
    db.commit()
    return {
        "id": brief.id,
        "plant_id": brief.plant_id,
        "brief_type": brief.brief_type,
        "period_key": brief.period_key,
        "timezone": brief.timezone,
        "summary_text": brief.summary_text,
        "summary_source": brief.summary_source,
        "payload": brief.payload,
        "is_synthetic": brief.is_synthetic,
    }


@router.get("/briefs/weekly")
def get_or_create_weekly_plan(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    brief = generate_weekly_plan(db, plant=plant, now_utc=utcnow())
    db.commit()
    return {
        "id": brief.id,
        "plant_id": brief.plant_id,
        "brief_type": brief.brief_type,
        "period_key": brief.period_key,
        "timezone": brief.timezone,
        "summary_text": brief.summary_text,
        "summary_source": brief.summary_source,
        "payload": brief.payload,
        "is_synthetic": brief.is_synthetic,
    }


@router.get("/compliance/calendar")
def get_compliance_calendar(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    weekly = generate_weekly_plan(db, plant=plant, now_utc=utcnow())
    db.commit()
    return {
        "plant_id": plant_id,
        "period_key": weekly.period_key,
        "support_statement": SUPPORT_NOT_CERTIFY_NOTICE,
        **weekly.payload,
    }


@router.get("/audit/export")
def export_plant_audit(
    format: Literal["json", "csv"] = Query(default="json"),
    limit: int = Query(default=200, ge=1, le=2000),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    rows = db.scalars(
        select(AuditEvent).where(AuditEvent.plant_id == plant_id).order_by(desc(AuditEvent.id)).limit(limit)
    ).all()
    items = [
        {
            "id": r.id,
            "case_id": r.case_id,
            "actor_role": r.actor_role,
            "kind": r.kind,
            "message": r.message,
            "event_hash": r.event_hash,
            "created_at_utc": r.created_at_utc.isoformat(),
        }
        for r in rows
    ]
    if format == "csv":
        buf = io.StringIO()
        fields = ["id", "case_id", "actor_role", "kind", "message", "event_hash", "created_at_utc"]
        writer = csv.DictWriter(buf, fieldnames=fields)
        writer.writeheader()
        for item in items:
            writer.writerow(item)
        return Response(content=buf.getvalue(), media_type="text/csv")
    return {"plant_id": plant_id, "count": len(items), "items": items}


@router.get("/pilot/report-30d")
def get_pilot_report_30d(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return generate_30d_pilot_report(db, plant_id=plant_id)


class SkillRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str | None = Field(default=None, max_length=64)


@router.get("/skills")
def list_manufacturing_skills(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    skills = skill_registry.list_skills()
    now = utcnow()
    return {
        "plant_id": plant_id,
        "count": len(skills),
        "skills": [
            {
                **s.model_dump(mode="json"),
                "prerequisites": skill_registry.check_skill_prerequisites(
                    db, skill_id=s.skill_id, plant_id=plant_id, actor=actor, now_utc=now,
                ).model_dump(mode="json"),
            }
            for s in skills
        ],
    }


@router.post("/skills/{skill_id}/run")
def run_manufacturing_skill(
    skill_id: str,
    body: SkillRunRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        res = skill_registry.execute_skill(
            db, skill_id=skill_id, plant_id=plant_id, actor=actor, case_id=body.case_id, now_utc=utcnow(),
        )
        db.commit()
        return res.model_dump(mode="json")
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from exc


@router.get("/cases/{case_id}/rca")
def get_case_cross_domain_rca(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.rca_capa import build_cross_domain_rca

    try:
        return build_cross_domain_rca(db, plant_id=plant_id, case_id=case_id, now_utc=utcnow()).model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


class CapaDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    create_action: bool = False


@router.post("/cases/{case_id}/capa-draft")
def create_case_capa_draft(
    case_id: str,
    body: CapaDraftRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.rca_capa import generate_capa_draft

    if actor.role not in {"Plant Manager", "Production Line Supervisor", "Workforce Coordinator"}:
        raise HTTPException(403, detail="Authorized operations role required.")
    try:
        draft = generate_capa_draft(
            db, plant_id=plant_id, case_id=case_id, actor=actor, now_utc=utcnow(), create_action=body.create_action,
        )
        db.commit()
        return draft.model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/cases/{case_id}/whatif")
def evaluate_case_whatif_comparison(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.whatif_service import run_case_whatif_comparison

    try:
        return run_case_whatif_comparison(db, plant_id=plant_id, case_id=case_id, now_utc=utcnow()).model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.get("/production/daily-report")
def get_daily_production_report(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.production_reporting import generate_daily_production_report

    try:
        return generate_daily_production_report(db, plant_id=plant_id, now_utc=utcnow()).model_dump(mode="json")
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/cases/{case_id}/production-loss-investigation")
def run_production_loss_investigation(
    case_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.production_reporting import investigate_production_loss

    try:
        res = investigate_production_loss(db, plant_id=plant_id, case_id=case_id, actor=actor, now_utc=utcnow())
        db.commit()
        return res
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


class NonconformanceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    defect_or_deviation: str = Field(..., min_length=3, max_length=280)
    line_id: str | None = None
    asset_id: str | None = None
    severity: Literal["Low", "Medium", "High", "Critical"] = "High"
    evidence_ids: list[str] | None = None
    create_capa: bool = True


@router.post("/cases/{case_id}/nonconformance")
def create_case_nonconformance(
    case_id: str,
    body: NonconformanceCreateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.ncr_workflow import process_nonconformance

    if actor.role not in {"Plant Manager", "Production Line Supervisor"}:
        raise HTTPException(403, detail="Plant Manager or Production Line Supervisor role required.")
    try:
        ncr, rca, capa = process_nonconformance(
            db,
            plant_id=plant_id,
            actor=actor,
            defect_or_deviation=body.defect_or_deviation,
            line_id=body.line_id,
            asset_id=body.asset_id,
            case_id=case_id,
            severity=body.severity,
            evidence_ids=body.evidence_ids,
            create_capa=body.create_capa,
            now_utc=utcnow(),
        )
        db.commit()
        return {
            "ncr": ncr.model_dump(mode="json"),
            "rca": rca.model_dump(mode="json"),
            "capa": capa.model_dump(mode="json") if capa is not None else None,
        }
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/ncr")
def create_plant_nonconformance(
    body: NonconformanceCreateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.services.ncr_workflow import process_nonconformance

    if actor.role not in {"Plant Manager", "Production Line Supervisor"}:
        raise HTTPException(403, detail="Plant Manager or Production Line Supervisor role required.")
    try:
        ncr, rca, capa = process_nonconformance(
            db,
            plant_id=plant_id,
            actor=actor,
            defect_or_deviation=body.defect_or_deviation,
            line_id=body.line_id,
            asset_id=body.asset_id,
            case_id=None,
            severity=body.severity,
            evidence_ids=body.evidence_ids,
            create_capa=body.create_capa,
            now_utc=utcnow(),
        )
        db.commit()
        return {
            "ncr": ncr.model_dump(mode="json"),
            "rca": rca.model_dump(mode="json"),
            "capa": capa.model_dump(mode="json") if capa is not None else None,
        }
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.get("/integrations/source-mappings")
def list_source_integration_mappings(
    plant_id: str = Depends(resolve_plant_id),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    from app.adapters.contracts import SOURCE_INTEGRATION_MAPPINGS

    return {
        "plant_id": plant_id,
        "count": len(SOURCE_INTEGRATION_MAPPINGS),
        "mappings": SOURCE_INTEGRATION_MAPPINGS,
        "advisory_only": True,
    }
