"""Deterministic sentinel scan of site permit and roster certification deadlines."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import Certification, Employee, IncidentCase, PermitToWorkStatus, Plant, SourceEvent
from app.services.config_service import ThresholdMap, get_threshold_map, valid_numeric_config
from app.detection.signals import emit_sentinel_signal

_BATCH = 40


def _warning(config: ThresholdMap, key: str) -> int:
    row = config.get(key)
    value = row.value_num if row else None
    return int(value) if value is not None and valid_numeric_config(key, value) else 0


def _unseen(plant: Plant, domain: str, key):
    return ~select(SourceEvent.id).where(
        SourceEvent.plant_id == plant.id,
        SourceEvent.source_domain == domain,
        SourceEvent.idempotency_key == key,
        SourceEvent.claims_idempotency_key.is_(True),
    ).exists()


def scan_expiry_sentinels(db: Session, *, plant: Plant, now_utc: datetime) -> int:
    now = ensure_utc(now_utc)
    today = now.astimezone(ZoneInfo(plant.timezone)).date()
    config = get_threshold_map(db, plant.id)
    warning_s = _warning(config, "sentinel_permit_warning_seconds")
    warning_days = _warning(config, "sentinel_certification_warning_days")

    permit_expiry = PermitToWorkStatus.expires_at_utc
    permit_stage = case((permit_expiry <= now, "elapsed"), else_="upcoming")
    permit_key = func.concat(
        "sentinel:permit:", PermitToWorkStatus.id, ":",
        func.to_char(func.timezone("UTC", permit_expiry), 'YYYYMMDDHH24MISSUS'), ":", permit_stage,
    )
    permits = db.execute(select(PermitToWorkStatus, permit_key, permit_stage).where(
        PermitToWorkStatus.plant_id == plant.id,
        PermitToWorkStatus.is_synthetic.is_(plant.is_synthetic),
        PermitToWorkStatus.status == "active",
        permit_expiry <= now + timedelta(seconds=warning_s),
        _unseen(plant, "ehs", permit_key),
    ).order_by(permit_expiry, PermitToWorkStatus.id).limit(_BATCH)).all()
    count = 0
    for permit, key, stage in permits:
        if permit.expires_at_utc is None:
            continue
        case_id = db.scalar(select(IncidentCase.id).where(
            IncidentCase.id == permit.case_id, IncidentCase.plant_id == plant.id,
            IncidentCase.is_synthetic.is_(plant.is_synthetic),
        )) if permit.case_id else None
        count += emit_sentinel_signal(
            db, plant, domain="ehs", key=key, detector="permit_expiry", stage=stage, now=now,
            case_id=case_id, zone_id=permit.zone_id, line_id=permit.line_id,
            evidence={
                "permit_record_id": permit.id, "expires_at_utc": ensure_utc(permit.expires_at_utc).isoformat(),
                "last_reported_status": permit.status,
                "source_updated_at_utc": ensure_utc(permit.source_updated_at_utc).isoformat(),
                "source_received_at_utc": ensure_utc(permit.received_at_utc).isoformat(),
                "warning_seconds": warning_s,
            },
        )

    cert_expiry = Certification.expires_on_date
    cert_stage = case((cert_expiry < today, "elapsed"), else_="upcoming")
    cert_key = func.concat(
        "sentinel:certification:", Certification.id, ":", func.to_char(cert_expiry, "YYYYMMDD"), ":", cert_stage,
    )
    last_date = today + timedelta(days=warning_days) if warning_days else today - timedelta(days=1)
    certifications = db.execute(select(Certification, cert_key, cert_stage)
        .join(Employee, Employee.id == Certification.employee_id).where(
            Employee.plant_id == plant.id, Employee.is_synthetic.is_(plant.is_synthetic), Employee.is_active.is_(True),
            cert_expiry <= last_date, _unseen(plant, "workforce", cert_key),
        ).order_by(cert_expiry, Certification.id).limit(_BATCH)).all()
    for cert, key, stage in certifications:
        if cert.expires_on_date is None:
            continue
        count += emit_sentinel_signal(
            db, plant, domain="workforce", key=key, detector="certification_expiry", stage=stage,
            now=now, employee_id=cert.employee_id,
            evidence={
                "certification_record_id": cert.id, "expires_on": cert.expires_on_date.isoformat(),
                "plant_timezone": plant.timezone, "warning_days": warning_days,
            },
        )
    return count
