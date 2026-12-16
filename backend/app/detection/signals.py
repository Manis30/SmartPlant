"""Atomic persistence for advisory sentinel transitions."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Plant, SourceEvent
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import source_payload_hash


def emit_sentinel_signal(
    db: Session, plant: Plant, *, domain: str, key: str, detector: str, stage: str,
    now: datetime, evidence: dict[str, Any], case_id: str | None = None,
    zone_id: str | None = None, line_id: str | None = None,
    employee_id: str | None = None,
    asset_id: str | None = None, source_id: str | None = None,
    observed_at: datetime | None = None,
    quality: str = "good",
) -> bool:
    payload = {
        "detector": detector,
        "stage": stage,
        "evidence": evidence,
        "advisory_only": True,
    }

    statement = insert(SourceEvent).values(
        id=str(uuid.uuid4()),
        plant_id=plant.id,
        source_domain=domain,
        source_id=source_id or f"sentinel:{detector}",
        idempotency_key=key,
        claims_idempotency_key=True,
        event_type=f"{detector}_{stage}".upper(),
        occurred_at_utc=observed_at or now,
        received_at_utc=now,
        case_id=case_id,
        zone_id=zone_id,
        line_id=line_id,
        employee_id=employee_id,
        asset_id=asset_id,
        config_version=plant.config_version,
        is_synthetic=plant.is_synthetic,
        payload=payload,
        payload_hash=source_payload_hash(payload),
        dedupe_status="accepted",
        quality_status=quality,
    ).on_conflict_do_nothing(
        index_elements=[
            SourceEvent.plant_id,
            SourceEvent.source_domain,
            SourceEvent.idempotency_key,
        ],
        index_where=SourceEvent.claims_idempotency_key.expression,
    ).returning(SourceEvent.id)

    event_id = db.scalar(statement)

    if event_id is None:
        return False

    live_bus.emit_durable(
        db,
        event_type="sentinel_signal",
        plant_id=plant.id,
        case_id=case_id,
        source_event_id=event_id,
        data={
            "plant_id": plant.id,
            "detector": detector,
            "stage": stage,
            "source_event_id": event_id,
            "is_synthetic": plant.is_synthetic,
        },
    )

    return True
