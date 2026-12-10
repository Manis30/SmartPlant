from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import EhsIncident, EvidenceRef, IncidentCase, PermitToWorkStatus, Plant, Zone
from app.services.config_service import next_prefixed_code
from app.core.time_utils import utcnow


PERMIT_STATUS_MAX_AGE_SECONDS = 300


def create_human_reported_ehs_incident(
    db: Session,
    *,
    zone_id: str,
    incident_type: str,
    severity: str,
    description: str,
    reported_by_role: str,
    reported_by_name: str,
    case_id: str | None,
    now_utc: datetime,
    plant_id: str = "PL-01",
    is_synthetic: bool | None = None,
    human_reported: bool = True,
) -> tuple[EhsIncident, EvidenceRef]:
    """
    Create an EHS incident and provenance-tagged evidence reference.
    Explicitly keeps certified emergency/fire procedures authoritative and does NOT claim live CCTV monitoring.
    """
    zone = db.get(Zone, zone_id)
    if not zone or zone.plant_id != plant_id:
        raise ValueError(f"Zone '{zone_id}' not found in plant '{plant_id}'")
    plant = db.get(Plant, plant_id)
    if not plant:
        raise ValueError(f"Plant '{plant_id}' not found")
    origin_is_synthetic = plant.is_synthetic if is_synthetic is None else is_synthetic

    ev = EvidenceRef(
        id=str(uuid.uuid4()),
        evidence_code=next_prefixed_code(db, EvidenceRef.evidence_code, "EVD-", 1001),
        case_id=case_id,
        evidence_type="EHS_REPORT" if human_reported else "EHS_PANEL_EVENT",
        source=f"Human report ({reported_by_role}) @ {zone.name}" if human_reported else f"Read-only fire panel event ({reported_by_name}) @ {zone.name}",
        description=(
            f"{'Human-reported' if human_reported else 'Panel-reported'} EHS incident: {incident_type} — {description} "
            f"({'synthetic development' if origin_is_synthetic else 'live plant'} evidence; no live CCTV monitoring)"
        ),
        quality_flag="good",
        payload={"zone_id": zone_id, "incident_type": incident_type, "severity": severity, "human_reported": human_reported, "live_cctv_claimed": False},
        captured_at_utc=ensure_utc(now_utc),
        is_synthetic=origin_is_synthetic,
    )
    db.add(ev)
    db.flush()

    inc = EhsIncident(
        id=str(uuid.uuid4()),
        ehs_code=next_prefixed_code(db, EhsIncident.ehs_code, "EHS-", 2401),
        plant_id=plant_id,
        case_id=case_id,
        reported_by_role=reported_by_role,
        reported_by_name=reported_by_name,
        zone_id=zone_id,
        line_id=zone.line_id,
        incident_type=incident_type,
        severity=severity,
        description=description,
        emergency_procedure_ref="Site Certified Fire & Emergency SOP-EHS-01 (authoritative — never overridden by AI)",
        hazard_cleared=False,
        capa_status="Open",
        evidence_ids=[ev.evidence_code],
        reported_at_utc=ensure_utc(now_utc),
        is_synthetic=origin_is_synthetic,
    )
    db.add(inc)
    db.flush()
    return inc, ev


def verify_ehs_clearance(db: Session, case_id: str) -> tuple[bool, list[dict[str, Any]], str]:
    incidents = db.scalars(select(EhsIncident).where(EhsIncident.case_id == case_id)).all()
    checks: list[dict[str, Any]] = []
    ok = True
    case = db.get(IncidentCase, case_id)
    line_ids = set(case.affected_lines or []) if case else set()
    line_ids.update(i.line_id for i in incidents if i.line_id)
    zone_ids = {i.zone_id for i in incidents}
    permit_filters = [PermitToWorkStatus.case_id == case_id]
    if line_ids:
        permit_filters.append(PermitToWorkStatus.line_id.in_(line_ids))
    if zone_ids:
        permit_filters.append(PermitToWorkStatus.zone_id.in_(zone_ids))
    permits = db.scalars(select(PermitToWorkStatus).where(or_(*permit_filters))).all()
    now = ensure_utc(utcnow())
    for permit in permits:
        age_s = (now - ensure_utc(permit.source_updated_at_utc)).total_seconds()
        fresh = -30 <= age_s <= PERMIT_STATUS_MAX_AGE_SECONDS
        permit_closed = permit.status in {"closed", "cancelled"}
        permit_ok = fresh and permit_closed
        if not permit_ok:
            ok = False
        reason = (
            f"status={permit.status}; source age={max(0, int(age_s))}s. Permit feeds are read-only and do not attest hazard clearance."
            if fresh else "Permit source status is stale or future-dated; current work authorization state is unknown."
        )
        checks.append({
            "name": f"Permit {permit.permit_id} site status",
            "ok": permit_ok,
            "detail": reason,
            "source_reference": permit.source_reference,
        })
    if not incidents and not permits:
        return True, [{"name": "No EHS incident or correlated permit attached", "ok": True, "detail": "N/A"}], "Not applicable"

    for inc in incidents:
        cleared = inc.hazard_cleared
        checks.append(
            {
                "name": f"{inc.ehs_code} hazard cleared",
                "ok": cleared,
                "detail": f"{inc.incident_type} in {inc.zone_id} — CAPA: {inc.capa_status}",
            }
        )
        ok = ok and cleared
    if not ok:
        explanation = "Permit status or authorized human EHS hazard clearance is pending."
    elif incidents:
        explanation = "Site permits are closed and authorized human EHS clearance/CAPA is recorded."
    elif permits:
        explanation = "Site permit status is closed; permit status alone does not constitute hazard clearance."
    else:
        explanation = "Not applicable"
    return ok, checks, explanation
