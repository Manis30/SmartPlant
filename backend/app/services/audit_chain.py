from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from app.core.time_utils import ensure_utc

GENESIS_HASH = "0" * 64


def canonical_audit_payload(
    *,
    event_id: int,
    plant_id: str,
    case_id: str | None,
    actor_role: str,
    actor_name: str,
    actor_issuer: str | None = None,
    actor_subject: str | None = None,
    kind: str,
    message: str,
    details: dict[str, Any] | None,
    created_at_utc: datetime,
    previous_hash: str,
) -> dict[str, Any]:
    payload = {
        "event_id": event_id,
        "plant_id": plant_id,
        "case_id": case_id,
        "actor_role": actor_role,
        "actor_name": actor_name,
        "kind": kind,
        "message": message,
        "details": details or {},
        "created_at_utc": ensure_utc(created_at_utc).isoformat(),
        "previous_hash": previous_hash,
    }
    # Keep hashes for historic entries stable; include stable identity for new entries.
    if actor_issuer is not None or actor_subject is not None:
        payload["actor_issuer"] = actor_issuer
        payload["actor_subject"] = actor_subject
    return payload


def compute_audit_hash(**fields: Any) -> str:
    payload = canonical_audit_payload(**fields)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def calculate_event_hash(event: Any) -> str:
    return compute_audit_hash(
        event_id=event.id,
        plant_id=event.plant_id,
        case_id=event.case_id,
        actor_role=event.actor_role,
        actor_name=event.actor_name,
        actor_issuer=getattr(event, "actor_issuer", None),
        actor_subject=getattr(event, "actor_subject", None),
        kind=event.kind,
        message=event.message,
        details=event.details,
        created_at_utc=event.created_at_utc,
        previous_hash=event.previous_hash or GENESIS_HASH,
    )
