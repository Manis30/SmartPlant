"""Authenticated EHS risk assessment, inspection and investigation records."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_edit_config, assert_can_execute, resolve_actor, resolve_plant_id
from app.core.time_utils import ensure_utc, utcnow
from app.db.session import get_db
from app.models import EhsAssuranceRecord, EhsIncident, EhsRiskMatrix, EvidenceRef, IncidentCase, WorkAction
from app.services.config_service import get_action_policy, get_plant
from app.services.ehs_assurance import ReviewRequest, RiskMatrix, classify_report
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import _acquire_xact_lock, append_case_event, log_audit, source_payload_hash

router = APIRouter()
_SUPPORT = "SmartPlant supports safety evidence collection and decisions. Regulatory certification rests with the responsible authority."


class MatrixRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matrix: RiskMatrix
    source_reference: str = Field(min_length=3, max_length=240)


class AssuranceRecordResponse(BaseModel):
    id: str
    incident_id: str
    plant_id: str
    record_kind: Literal["risk_assessment", "inspection", "investigation"]
    matrix_version: int | None
    evidence_ids: list[str]
    result: dict
    observed_at_utc: datetime
    created_at_utc: datetime
    is_synthetic: bool
    clearance_performed: Literal[False] = False


def _identity(actor: ActorContext, *, is_synthetic: bool) -> tuple[str, str]:
    if actor.auth_mode == "oidc" and actor.issuer and actor.subject:
        return actor.issuer, actor.subject
    if is_synthetic and actor.is_synthetic_role_switch:
        return "smartplant:synthetic", actor.role
    raise HTTPException(403, detail="A verified human identity is required.")


def _require_ehs_role(actor: ActorContext) -> None:
    if actor.role not in {"Plant Manager", "Production Line Supervisor"}:
        raise HTTPException(403, detail="Plant Manager or Production Line Supervisor required.")


def _record_response(row: EhsAssuranceRecord) -> AssuranceRecordResponse:
    return AssuranceRecordResponse(
        id=row.id, incident_id=row.incident_id, plant_id=row.plant_id,
        record_kind=cast(Literal["risk_assessment", "inspection", "investigation"], row.record_kind),
        matrix_version=row.matrix_version, evidence_ids=row.evidence_ids, result=row.result,
        observed_at_utc=row.observed_at_utc, created_at_utc=row.created_at_utc, is_synthetic=row.is_synthetic,
    )


@router.post("/ehs/risk-matrices", status_code=201)
def publish_risk_matrix(
    body: MatrixRequest, plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db), actor: ActorContext = Depends(resolve_actor),
) -> dict:
    if actor.role != "Plant Manager":
        raise HTTPException(403, detail="Plant Manager required.")
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    plant = get_plant(db, plant_id)
    issuer, subject = _identity(actor, is_synthetic=plant.is_synthetic)
    reference = body.source_reference.strip()
    if len(reference) < 3:
        raise HTTPException(422, detail="A reviewed source reference is required.")
    _acquire_xact_lock(db, "ehs_risk_matrix", plant_id)
    version = int(db.scalar(select(func.max(EhsRiskMatrix.version)).where(EhsRiskMatrix.plant_id == plant_id)) or 0) + 1
    now = utcnow()
    row = EhsRiskMatrix(
        plant_id=plant_id, version=version, matrix=body.matrix.model_dump(mode="json"),
        source_reference=reference, reviewer_issuer=issuer, reviewer_subject=subject,
        is_synthetic=plant.is_synthetic, created_at_utc=now,
    )
    db.add(row)
    log_audit(
        db, plant_id=plant_id, actor_role=actor.role, actor_name=actor.actor_name, actor_issuer=issuer,
        actor_subject=subject, kind="ehs_risk_matrix_published", message="Published a site-reviewed EHS risk matrix.",
        details={"version": version, "source_reference": reference, "is_synthetic": plant.is_synthetic}, at_utc=now,
    )
    db.commit()
    return {"plant_id": plant_id, "version": version, "source_reference": reference,
            "is_synthetic": plant.is_synthetic, "support_statement": _SUPPORT}


@router.get("/ehs/risk-matrices/current")
def current_risk_matrix(
    plant_id: str = Depends(resolve_plant_id), db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict:
    _require_ehs_role(actor)
    plant = get_plant(db, plant_id)
    matrix = db.scalar(select(EhsRiskMatrix).where(
        EhsRiskMatrix.plant_id == plant_id, EhsRiskMatrix.is_synthetic.is_(plant.is_synthetic),
    ).order_by(EhsRiskMatrix.version.desc()).limit(1))
    if matrix is None:
        raise HTTPException(404, detail="No reviewed matrix for this plant and data mode.")
    return {
        "plant_id": plant_id, "version": matrix.version, "matrix": matrix.matrix,
        "source_reference": matrix.source_reference, "effective_from_utc": matrix.created_at_utc.isoformat(),
        "is_synthetic": matrix.is_synthetic, "support_statement": _SUPPORT,
    }


@router.post("/ehs/incidents/{ehs_id}/reviews", response_model=AssuranceRecordResponse)
def record_incident_review(
    ehs_id: str, body: ReviewRequest, plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db), actor: ActorContext = Depends(resolve_actor),
) -> AssuranceRecordResponse:
    _require_ehs_role(actor)
    inc = db.scalar(select(EhsIncident).where(EhsIncident.id == ehs_id, EhsIncident.plant_id == plant_id))
    if inc is None or inc.case_id is None:
        raise HTTPException(404, detail="An incident with a reviewable case is required.")
    case = db.scalar(select(IncidentCase).where(
        IncidentCase.id == inc.case_id, IncidentCase.plant_id == plant_id,
        IncidentCase.is_synthetic.is_(inc.is_synthetic),
    ).with_for_update())
    if case is None:
        raise HTTPException(404, detail="Incident case is unavailable.")
    db.refresh(inc, with_for_update=True)
    issuer, subject = _identity(actor, is_synthetic=inc.is_synthetic)
    if body.kind == "inspection" and not inc.is_synthetic:
        policy = get_action_policy(db, plant_id, "ehs_hazard_clearance")
        if not policy or policy.tier != 4 or actor.role not in (policy.approver_roles or ()):
            raise HTTPException(403, detail="The current clearance policy must authorize the inspector.")
        assert_can_execute(actor.role, "ehs", db=db, plant_id=plant_id, action_kind="ehs_hazard_clearance")
    now = utcnow()
    observed = ensure_utc(body.observed_at_utc)
    normalized = body.model_dump(mode="json", exclude={"idempotency_key"})
    normalized["observed_at_utc"] = observed.isoformat()
    digest = source_payload_hash({**normalized, "issuer": issuer, "subject": subject})
    existing = db.scalar(select(EhsAssuranceRecord).where(
        EhsAssuranceRecord.plant_id == plant_id, EhsAssuranceRecord.incident_id == inc.id,
        EhsAssuranceRecord.idempotency_key == body.idempotency_key,
    ))
    if existing:
        if existing.request_hash != digest:
            raise HTTPException(409, detail="The review key is already bound to another observation.")
        return _record_response(existing)
    if inc.hazard_cleared or case.status == "Closed":
        raise HTTPException(409, detail="A cleared or closed incident cannot accept a new review.")
    if not ensure_utc(inc.reported_at_utc) <= observed <= now:
        raise HTTPException(422, detail="Observation time must be between incident report and receipt.")
    cited = list(dict.fromkeys(body.evidence_ids))
    evidence = list(db.scalars(select(EvidenceRef).where(
        EvidenceRef.case_id == case.id, EvidenceRef.evidence_code.in_(cited),
        EvidenceRef.is_synthetic.is_(inc.is_synthetic), EvidenceRef.quality_flag == "good",
    )))
    if len(evidence) != len(cited) or any(ensure_utc(row.captured_at_utc) > observed for row in evidence):
        raise HTTPException(422, detail="Evidence must be good quality, case-bound, and captured by the observation time.")
    if body.kind == "inspection" and body.inspection_type == "reinspection":
        capa = db.scalar(select(WorkAction).where(
            WorkAction.case_id == case.id, WorkAction.is_synthetic.is_(inc.is_synthetic),
            WorkAction.recommendation_id == f"REC-{case.case_code}-EHS-{inc.ehs_code}",
            WorkAction.restricted_action_type == "ehs_hazard_clearance", WorkAction.status == "Completed",
        ).order_by(WorkAction.completed_at_utc.desc(), WorkAction.id.desc()).limit(1))
        if (
            capa is None or not capa.completed_at_utc or observed < ensure_utc(capa.completed_at_utc)
            or not any(row.evidence_type == "WORK_LOG" and row.evidence_code in (capa.evidence_ids or []) for row in evidence)
        ):
            raise HTTPException(409, detail="Reinspection requires completed incident CAPA and its linked work evidence.")
    result = body.model_dump(mode="json", exclude={"kind", "evidence_ids", "observed_at_utc", "idempotency_key"})
    version = None
    if body.kind == "risk_assessment":
        matrix = db.scalar(select(EhsRiskMatrix).where(
            EhsRiskMatrix.plant_id == plant_id, EhsRiskMatrix.is_synthetic.is_(inc.is_synthetic),
            EhsRiskMatrix.created_at_utc <= observed,
        ).order_by(EhsRiskMatrix.version.desc()).limit(1))
        if matrix is None:
            raise HTTPException(422, detail="No site-reviewed risk matrix was effective when observed.")
        grid = RiskMatrix.model_validate(matrix.matrix)
        if body.likelihood > len(grid.likelihood_levels) or body.severity > len(grid.severity_levels):
            raise HTTPException(422, detail="The stated likelihood or severity is outside the effective matrix.")
        result.update(risk_band=grid.cells[body.likelihood - 1][body.severity - 1],
                      matrix_source_reference=matrix.source_reference)
        version = matrix.version
    row = EhsAssuranceRecord(
        id=str(uuid.uuid4()), plant_id=plant_id, incident_id=inc.id, record_kind=body.kind,
        idempotency_key=body.idempotency_key, request_hash=digest, matrix_version=version,
        evidence_ids=cited, result=result, actor_issuer=issuer, actor_subject=subject,
        observed_at_utc=observed, created_at_utc=now, is_synthetic=inc.is_synthetic,
    )
    db.add(row)
    details = {"incident_id": inc.id, "review_id": row.id, "record_kind": body.kind, "evidence_ids": cited}
    append_case_event(
        db, case, event_kind="ehs_review_recorded", to_status=None, actor_role=actor.role,
        actor_name=actor.actor_name, summary="EHS review recorded.", details=details, at_utc=now,
    )
    audit = log_audit(
        db, plant_id=plant_id, case_id=case.id, actor_role=actor.role, actor_name=actor.actor_name,
        actor_issuer=issuer, actor_subject=subject, kind="ehs_review_recorded", message="EHS review recorded.",
        details=details, at_utc=now,
    )
    live_bus.emit_durable(
        db, event_type="case_updated", data={"plant_id": plant_id, "case_id": case.id, "review_id": row.id},
        plant_id=plant_id, case_id=case.id, audit_event_id=audit.id,
    )
    db.commit()
    return _record_response(row)


@router.get("/ehs/incidents/{ehs_id}/reviews")
def list_incident_reviews(
    ehs_id: str, page: int = Query(1, ge=1, le=1000), page_size: int = Query(25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id), db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict:
    _require_ehs_role(actor)
    inc = db.scalar(select(EhsIncident).where(EhsIncident.id == ehs_id, EhsIncident.plant_id == plant_id))
    if inc is None:
        raise HTTPException(404, detail="EHS incident not found.")
    rows = db.scalars(select(EhsAssuranceRecord).where(
        EhsAssuranceRecord.plant_id == plant_id, EhsAssuranceRecord.incident_id == ehs_id,
        EhsAssuranceRecord.is_synthetic.is_(inc.is_synthetic),
    ).order_by(EhsAssuranceRecord.observed_at_utc.desc(), EhsAssuranceRecord.id.desc())
        .offset((page - 1) * page_size).limit(page_size + 1)).all()
    corrective_actions = []
    if inc.case_id:
        actions = db.scalars(select(WorkAction).join(IncidentCase, IncidentCase.id == WorkAction.case_id).where(
            IncidentCase.id == inc.case_id, IncidentCase.plant_id == plant_id,
            IncidentCase.is_synthetic.is_(inc.is_synthetic), WorkAction.is_synthetic.is_(inc.is_synthetic),
            WorkAction.recommendation_id == func.concat("REC-", IncidentCase.case_code, "-EHS-", inc.ehs_code),
            WorkAction.restricted_action_type == "ehs_hazard_clearance",
        ).order_by(WorkAction.created_at_utc.desc(), WorkAction.id.desc()).limit(20)).all()
        corrective_actions = [{
            "action_id": row.id, "action_code": row.action_code, "owner_role": row.owner_role,
            "status": row.status, "due_at_utc": row.due_utc.isoformat() if row.due_utc else None,
            "evidence_ids": row.evidence_ids or [],
        } for row in actions]
    return {
        "incident_id": inc.id, "case_id": inc.case_id, "hazard_cleared": inc.hazard_cleared,
        "capa_status": inc.capa_status, "report_classification": classify_report(inc.incident_type, inc.description),
        "page": page, "has_more": len(rows) > page_size,
        "reviews": [_record_response(row).model_dump(mode="json") for row in rows[:page_size]],
        "corrective_actions": corrective_actions,
        "support_statement": _SUPPORT,
    }
