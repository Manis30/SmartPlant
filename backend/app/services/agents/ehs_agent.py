from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import EhsIncident, EvidenceRef, Zone
from app.services.config_service import next_prefixed_code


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
) -> tuple[EhsIncident, EvidenceRef]:
    """
    Create a human-reported EHS incident and synthetic evidence reference.
    Explicitly keeps certified emergency/fire procedures authoritative and does NOT claim live CCTV monitoring.
    """
    zone = db.get(Zone, zone_id)
    if not zone or zone.plant_id != plant_id:
        raise ValueError(f"Zone '{zone_id}' not found in plant '{plant_id}'")

    ev = EvidenceRef(
        id=str(uuid.uuid4()),
        evidence_code=next_prefixed_code(db, EvidenceRef.evidence_code, "EVD-", 1001),
        case_id=case_id,
        evidence_type="EHS_REPORT",
        source=f"Human report ({reported_by_role}) @ {zone.name}",
        description=f"Human-reported EHS incident: {incident_type} — {description} (synthetic case evidence; no live CCTV monitoring)",
        quality_flag="good",
        payload={"zone_id": zone_id, "incident_type": incident_type, "severity": severity, "live_cctv_claimed": False},
        captured_at_utc=ensure_utc(now_utc),
        is_synthetic=True,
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
    )
    db.add(inc)
    db.flush()
    return inc, ev


def verify_ehs_clearance(db: Session, case_id: str) -> tuple[bool, list[dict[str, Any]], str]:
    incidents = db.scalars(select(EhsIncident).where(EhsIncident.case_id == case_id)).all()
    if not incidents:
        return True, [{"name": "No EHS incident attached", "ok": True, "detail": "N/A"}], "Not applicable"

    checks: list[dict[str, Any]] = []
    ok = True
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
    return ok, checks, "EHS hazard cleared and CAPA logged." if ok else "EHS hazard clearance pending."
