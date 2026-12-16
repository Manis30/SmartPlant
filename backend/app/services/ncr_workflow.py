"""Nonconformance Report (NCR -> RCA -> CAPA) governed operational workflow."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import IncidentCase, Plant
from app.schemas.contracts import NonconformanceReportContract
from app.services.rca_capa import CapaDraft, CrossDomainRcaReport, build_cross_domain_rca, generate_capa_draft
from app.services.recovery_coordinator import append_case_event, log_audit


def process_nonconformance(
    db: Session,
    *,
    plant_id: str,
    actor: ActorContext,
    defect_or_deviation: str,
    line_id: str | None = None,
    asset_id: str | None = None,
    case_id: str | None = None,
    severity: Literal["Low", "Medium", "High", "Critical"] = "High",
    evidence_ids: list[str] | None = None,
    create_capa: bool = True,
    now_utc: datetime | None = None,
) -> tuple[NonconformanceReportContract, CrossDomainRcaReport, CapaDraft | None]:
    """
    Create or correlate a Nonconformance Report (NCR), run cross-domain RCA, and draft
    an approval-gated CAPA without automatically clearing hazards or actuating machinery.
    """
    now = ensure_utc(now_utc or utcnow())
    plant = db.get(Plant, plant_id)
    if plant is None:
        raise ValueError(f"Plant '{plant_id}' not found.")

    case: IncidentCase | None = None
    if case_id:
        case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if case is None:
        affected_lines = [line_id] if line_id else []
        affected_assets = [asset_id] if asset_id else []
        case = IncidentCase(
            id=str(uuid.uuid4()),
            case_code=f"NCR-{uuid.uuid4().hex[:8].upper()}",
            plant_id=plant_id,
            title=f"Nonconformance: {defect_or_deviation[:180]}",
            cause="Nonconformance under deterministic RCA",
            primary_domain="ehs",
            domains_involved=["ehs", "utilities"] if asset_id else ["ehs"],
            affected_lines=affected_lines,
            affected_assets=affected_assets,
            severity=severity,
            status="Case Opened",
            opened_at_utc=now,
            last_event_at_utc=now,
            is_synthetic=plant.is_synthetic,
        )
        db.add(case)
        db.flush()

    ncr_code = f"NCR-{uuid.uuid4().hex[:8].upper()}"
    rca = build_cross_domain_rca(db, plant_id=plant_id, case_id=case.id, now_utc=now)
    capa = (
        generate_capa_draft(db, plant_id=plant_id, case_id=case.id, actor=actor, now_utc=now, create_action=True)
        if create_capa
        else None
    )
    all_evidence = list(dict.fromkeys([*(evidence_ids or []), *rca.supporting_evidence_ids]))
    lead_cause = (
        rca.confirmed_root_causes[0].title
        if rca.confirmed_root_causes
        else rca.suspected_root_causes[0].title
        if rca.suspected_root_causes
        else "Under qualified investigation"
    )
    contract = NonconformanceReportContract(
        ncr_code=ncr_code,
        plant_id=plant_id,
        case_id=case.id,
        case_code=case.case_code,
        line_id=line_id or (case.affected_lines[0] if case.affected_lines else None),
        asset_id=asset_id or (case.affected_assets[0] if case.affected_assets else None),
        defect_or_deviation=defect_or_deviation.strip(),
        containment_action="Hold affected lot/line output pending qualified supervisor & QA inspection.",
        severity=severity,
        suspected_cause=lead_cause,
        disposition="capa_required" if capa else "pending_review",
        capa_action_id=capa.action_id if capa else None,
        evidence_ids=all_evidence,
        is_synthetic=case.is_synthetic,
    )
    append_case_event(
        db,
        case,
        event_kind="ncr_recorded",
        to_status=case.status,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Recorded {ncr_code}: {defect_or_deviation[:160]}",
        details=contract.model_dump(mode="json"),
        at_utc=now,
    )
    log_audit(
        db,
        plant_id=plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="ncr_processed",
        message=f"Processed nonconformance {ncr_code} (disposition={contract.disposition}).",
        details={"ncr_code": ncr_code, "capa_action_id": contract.capa_action_id},
        at_utc=now,
    )
    return contract, rca, capa
