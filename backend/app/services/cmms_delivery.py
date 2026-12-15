from __future__ import annotations

import logging
import os
from datetime import timedelta
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from app.core.config import get_settings
from app.core.time_utils import utcnow
from app.db.session import SessionLocal
from app.models import CmmsWorkRequestDraft, IncidentCase, PlantCmmsRoute, WorkAction
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import append_case_event, log_audit

logger = logging.getLogger("smartplant.cmms")


def deliver_cmms_work_request_batch(limit: int = 10) -> int:
    """Send explicitly queued CMMS drafts once; ambiguous outcomes are never retried automatically."""
    settings = get_settings()
    if not settings.enable_external_cmms:
        return 0

    now = utcnow()
    batch: list[dict[str, object]] = []
    with SessionLocal() as db:
        interrupted = db.scalars(
            select(CmmsWorkRequestDraft).where(
                CmmsWorkRequestDraft.status == "sending",
                CmmsWorkRequestDraft.attempted_at_utc <= now - timedelta(minutes=2),
            )
        ).all()
        for draft in interrupted:
            draft.status = "unknown"
            draft.error_category = "worker_interrupted_after_dispatch"

        drafts = db.scalars(
            select(CmmsWorkRequestDraft)
            .join(PlantCmmsRoute, PlantCmmsRoute.plant_id == CmmsWorkRequestDraft.plant_id)
            .where(CmmsWorkRequestDraft.status == "queued", PlantCmmsRoute.enabled.is_(True))
            .order_by(CmmsWorkRequestDraft.created_at_utc, CmmsWorkRequestDraft.id)
            .with_for_update(skip_locked=True)
            .limit(max(1, min(50, limit)))
        ).all()
        for draft in drafts:
            route = db.get(PlantCmmsRoute, draft.plant_id)
            if not route:
                draft.status = "failed"
                draft.error_category = "route_missing"
                continue
            case = db.get(IncidentCase, draft.case_id)
            action = db.get(WorkAction, draft.work_action_id)
            if not case or not action:
                draft.status = "failed"
                draft.error_category = "action_or_case_missing"
                continue
            if case.is_synthetic or action.is_synthetic:
                draft.status = "rejected"
                draft.error_category = "synthetic_action_submission_blocked"
                continue
            token = os.environ.get(route.bearer_token_env_var, "").strip()
            draft.status = "sending"
            draft.attempted_at_utc = now
            draft.attempt_count += 1
            batch.append(
                {
                    "draft_id": draft.id,
                    "plant_id": draft.plant_id,
                    "endpoint_url": route.endpoint_url,
                    "token": token,
                    "payload": draft.payload,
                }
            )
        db.commit()

    for item in batch:
        draft_id = str(item["draft_id"])
        endpoint = str(item["endpoint_url"])
        token = str(item["token"])
        parsed = urlparse(endpoint)
        host = (parsed.hostname or "").lower()
        allowed_hosts = settings.cmms_allowed_hosts_list
        status = "unknown"
        error_category = None
        response_code = None
        if not token:
            status, error_category = "failed", "bearer_token_unavailable"
        elif parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
            status, error_category = "failed", "invalid_endpoint_url"
        elif not allowed_hosts:
            status, error_category = "failed", "endpoint_host_allowlist_not_configured"
        elif host not in allowed_hosts:
            status, error_category = "failed", "endpoint_host_not_allowed"
        else:
            try:
                response = httpx.post(
                    endpoint,
                    json=item["payload"],
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Idempotency-Key": draft_id,
                        "X-SmartPlant-Draft-ID": draft_id,
                    },
                    timeout=httpx.Timeout(10.0, connect=3.0),
                    follow_redirects=False,
                )
                response_code = response.status_code
                if 200 <= response.status_code < 300:
                    status = "accepted"
                elif response.status_code < 500:
                    status, error_category = "rejected", f"http_{response.status_code}"
                else:
                    status, error_category = "unknown", f"http_{response.status_code}"
            except httpx.ConnectError:
                status, error_category = "failed", "connection_failed"
            except Exception as exc:
                status, error_category = "unknown", type(exc).__name__.lower()[:64]

        with SessionLocal() as db:
            draft_row = db.get(CmmsWorkRequestDraft, draft_id)
            if not draft_row:
                continue
            draft_row.status = status
            draft_row.response_code = response_code
            draft_row.error_category = error_category
            if status == "accepted":
                draft_row.accepted_at_utc = utcnow()
            case = db.get(IncidentCase, draft_row.case_id)
            if case:
                summary = (
                    f"Configured CMMS endpoint accepted draft {draft_row.id} (HTTP {response_code})."
                    if status == "accepted"
                    else f"CMMS draft {draft_row.id} ended with receipt status '{status}' ({error_category or 'no_error_category'})."
                )
                append_case_event(
                    db,
                    case,
                    event_kind=f"cmms_submission_{status}",
                    to_status=case.status,
                    actor_role="CMMS Connector",
                    actor_name="CMMS Delivery Worker",
                    summary=summary,
                    details={"draft_id": draft_row.id, "response_code": response_code, "error_category": error_category},
                    at_utc=utcnow(),
                )
                log_audit(
                    db,
                    plant_id=draft_row.plant_id,
                    case_id=case.id,
                    actor_role="CMMS Connector",
                    actor_name="CMMS Delivery Worker",
                    kind="cmms_submission_receipt",
                    message=summary,
                    details={"draft_id": draft_row.id, "status": status, "response_code": response_code, "error_category": error_category},
                )
                live_bus.emit_durable(
                    db,
                    event_type="cmms_submission_receipt",
                    plant_id=draft_row.plant_id,
                    case_id=case.id,
                    data={"draft_id": draft_row.id, "status": status, "response_code": response_code},
                )
            db.commit()
        if status != "accepted":
            logger.warning(
                "CMMS submission did not confirm success (draft_id=%s, status=%s, category=%s)",
                draft_id,
                status,
                error_category,
            )
    return len(batch)
