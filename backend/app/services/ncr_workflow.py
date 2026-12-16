"""Nonconformance Report (NCR -> RCA -> CAPA) governed operational workflow."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import EvidenceRef, IncidentCase, Plant
from app.schemas.contracts import DailyProductionReportContract, NonconformanceReportContract
from app.services.rca_capa import CapaDraft, CrossDomainRcaReport, build_cross_domain_rca, generate_capa_draft
from app.services.recovery_coordinator import append_case_event, log_audit


def should_open_ncr_for_production_loss(
    db: Session,
    *,
    plant_id: str,
    case_id: str,
    report: DailyProductionReportContract | None = None,
) -> dict[str, Any]:
    """Ensure pure downtime or throughput shortfalls do NOT automatically open an NCR without quality/defect evidence."""
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    has_scrap = bool(report and any((ln.scrap_units or 0.0) > 0.0 for ln in report.lines))
    quality_ev = db.scalars(
        select(EvidenceRef.evidence_code).where(
            EvidenceRef.case_id == case_id,
            EvidenceRef.evidence_type.in_(["QUALITY", "NCR", "INSPECTION", "EHS_REPORT"]),
        )
    ).all()
    if has_scrap or quality_ev:
        return {
            "ncr_recommended": True,
            "reason": "nonconformance_or_scrap_evidence_present",
            "evidence_ids": list(quality_ev),
        }
    title_lower = (case.title if case else "").lower()
    if any(kw in title_lower for kw in ("scrap", "defect", "nonconformance", "out-of-spec", "tolerance", "leak")):
        return {
            "ncr_recommended": True,
            "reason": "explicit_defect_deviation_reported",
            "evidence_ids": [],
        }
    return {
        "ncr_recommended": False,
        "reason": "production_shortfall_or_downtime_without_quality_nonconformance_evidence",
        "evidence_ids": [],
    }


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
    require_ncr_evidence: bool = False,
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
    if require_ncr_evidence and not (evidence_ids or []):
        gate = should_open_ncr_for_production_loss(db, plant_id=plant_id, case_id=case_id or "")
        if not gate["ncr_recommended"]:
            raise ValueError("nonconformance_evidence_required: Pure shortfall or downtime does not justify an NCR.")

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
