from __future__ import annotations

import csv
import io
import os
import uuid
from datetime import date, timedelta
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import (
    ActorContext,
    assert_can_execute,
    require_ingestion_scope,
    resolve_actor,
    resolve_ingestion_actor,
    resolve_ingestion_plant_id,
    resolve_plant_id,
)
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import (
    ActionCommitment,
    ApprovalRecord,
    CmmsWorkRequestDraft,
    EhsIncident,
    PermitToWorkStatus,
    EhsPanelHeartbeat,
    Employee,
    EvidenceRef,
    EventIngestJob,
    IncidentCase,
    ManualIssueReport,
    ManualProductionObservation,
    PlantCmmsRoute,
    ProductionOrder,
    ProductionLine,
    PlantActionPolicy,
    Shift,
    ShiftHandover,
    ScheduledJob,
    SourceEvent,
    TagMapping,
    UtilityAsset,
    WorkforceCandidateEval,
    WorkAction,
    Zone,
)
from app.schemas.api import (
    EhsReportRequest,
    EhsClearanceRequest,
    EnergyTriggerRequest,
    CmmsResubmissionRequest,
    EhsPanelEventRequest,
    EhsPanelHeartbeatRequest,
    ProductionContextEventRequest,
    UtilityInjectRequest,
    WorkforceAbsenceRequest,
    WorkforceChangeEventRequest,
    ManualIssueReportRequest,
    ManualProductionObservationRequest,
)
from app.services.agents.energy_agent import compute_energy_overview, detect_energy_opportunities, evaluate_energy_mv
from app.services.event_ingest_queue import (
    enqueue_event_job, find_ingest_job, ingest_job_hash, list_ingest_jobs, serialize_ingest_job,
)
from app.services.impact_ledger import recalculate_case_impact_ledger
from app.services.production_ingest import ingest_production_context_event
from app.services.agents.workforce_agent import (
    assess_workforce_staffing_risk,
    compute_workforce_analytics,
    current_shift_for_time,
    evaluate_workforce_candidates,
)
from app.services.config_service import get_num_config, get_plant, get_threshold_map, valid_numeric_config
from app.services.agents.ehs_agent import PERMIT_STATUS_MAX_AGE_SECONDS
from app.services.ehs_assurance import classify_report, reinspection_allows_clearance
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    EventKeyConflict,
    find_claimed_source_event,
    replay_source_result,
    source_payload_hash,
    append_case_event,
    generate_shift_handover,
    open_ehs_human_case,
    process_energy_event,
    process_utility_sensor_event,
    process_workforce_absence_event,
    process_workforce_change_event,
    _action_plan_snapshot_hash,
    _acquire_xact_lock,
    log_audit,
)
from app.services.serializers import serialize_case_detail
from app.services.plant_clock import plant_now_utc

router = APIRouter()


@router.post("/manual-issues")
def report_manual_issue(
    body: ManualIssueReportRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail="Plant not found")
    row = ManualIssueReport(
        id=str(uuid.uuid4()), plant_id=plant_id, location=body.location,
        description=body.description, severity=body.severity, line_id=body.line_id,
        asset_id=body.asset_id, reported_by_issuer=actor.issuer,
        reported_by_subject=actor.subject or actor.actor_name, is_synthetic=plant.is_synthetic,
    )
    db.add(row)
    log_audit(db, plant_id=plant_id, actor_role=actor.role, actor_name=actor.actor_name,
              kind="manual_issue_reported", message=f"Manual issue reported at {body.location}.",
              at_utc=utcnow(), details={"report_id": row.id, "severity": body.severity})
    db.commit()
    return {"id": row.id, "status": row.status, "plant_id": plant_id, "reported_at_utc": row.reported_at_utc.isoformat(), "is_synthetic": row.is_synthetic}


@router.get("/manual-issues")
def list_manual_issues(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ManualIssueReport)
        .where(ManualIssueReport.plant_id == plant_id)
        .order_by(desc(ManualIssueReport.reported_at_utc))
        .limit(200)
    ).all()
    return [
        {
            "id": row.id,
            "plant_id": row.plant_id,
            "location": row.location,
            "description": row.description,
            "severity": row.severity,
            "line_id": row.line_id,
            "asset_id": row.asset_id,
            "status": row.status,
            "reported_by_issuer": row.reported_by_issuer,
            "reported_by_subject": row.reported_by_subject,
            "reported_at_utc": row.reported_at_utc.isoformat(),
            "is_synthetic": row.is_synthetic,
        }
        for row in rows
    ]


@router.post("/production/manual-observation")
def record_manual_production_observation(
    body: ManualProductionObservationRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    case = db.get(IncidentCase, body.case_id)
    line = db.get(ProductionLine, body.line_id)
    if not case or case.plant_id != plant_id or not line or line.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Case or production line not found for plant.")
    if actor.issuer and actor.issuer == body.confirmer_issuer and actor.subject == body.confirmer_subject:
        raise HTTPException(status_code=422, detail="Manual production evidence requires a second identity for confirmation.")
    row = ManualProductionObservation(
        id=str(uuid.uuid4()), plant_id=plant_id, case_id=case.id, line_id=line.id,
        observed_at_utc=ensure_utc(body.observed_at_utc), status=body.status,
        good_units_total=body.good_units_total, scrap_units_total=body.scrap_units_total,
        recorded_by_issuer=actor.issuer, recorded_by_subject=actor.subject,
        confirmed_by_issuer=body.confirmer_issuer, confirmed_by_subject=body.confirmer_subject,
        confirmation_status="confirmed", is_synthetic=case.is_synthetic,
    )
    db.add(row)
    log_audit(db, plant_id=plant_id, case_id=case.id, actor_role=actor.role, actor_name=actor.actor_name,
              kind="manual_production_observation_confirmed", message=f"Manual production observation recorded for {line.id}.",
              at_utc=utcnow(), details={"observation_id": row.id, "confirmed_by_issuer": body.confirmer_issuer, "confirmed_by_subject": body.confirmer_subject})
    db.commit()
    return {"id": row.id, "case_id": row.case_id, "line_id": row.line_id, "confirmation_status": row.confirmation_status, "is_synthetic": row.is_synthetic}


def _sim_now(db: Session, plant_id: str = "PL-01"):
    return plant_now_utc(db, plant_id)


def _accepted_job_response(job: EventIngestJob, tz: str, *, created: bool) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content={
            "accepted": True,
            "queued": True,
            "duplicate": not created,
            "advisory_only": True,
            **serialize_ingest_job(job, tz),
        },
    )


def _conflict_job_response(job: EventIngestJob, tz: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "accepted": False,
            "outcome": "conflict",
            "detail": (
                f"Idempotency key '{job.idempotency_key}' in plant '{job.plant_id}' "
                f"for domain '{job.source_domain}' already exists with a different payload."
            ),
            **serialize_ingest_job(job, tz),
        },
    )


def _source_metadata(body: Any, *, fallback_source: str, source_ts_utc, is_synthetic: bool) -> dict[str, Any]:
    return {
        "source_id": body.source_id or fallback_source,
        "source_sequence": body.source_sequence,
        "schema_version": body.schema_version,
        "source_ts_utc": ensure_utc(source_ts_utc).isoformat() if source_ts_utc is not None else None,
        "is_synthetic": is_synthetic,
    }


def _check_source_time(source_time, received_at, *, max_age: timedelta, future_skew: timedelta = timedelta(seconds=30)) -> None:
    elapsed = received_at - ensure_utc(source_time)
    if elapsed < -future_skew or elapsed > max_age:
        raise HTTPException(status_code=422, detail="Source timestamp is outside the server delivery window.")


def _source_window(db: Session, plant_id: str, domain: str, *, synthetic_age: timedelta) -> tuple[timedelta, timedelta]:
    tmap = get_threshold_map(db, plant_id)
    future = get_num_config(tmap, "ingest_max_future_skew_s", 30.0)
    key = {"utilities": "ingest_max_backfill_utilities_s", "energy": "ingest_max_backfill_energy_s", "panel": "ingest_max_backfill_panel_s"}.get(domain, "ingest_max_backfill_s")
    age = get_num_config(tmap, key, synthetic_age.total_seconds())
    return timedelta(seconds=future), timedelta(seconds=age)


def _reject_live_feed_to_synthetic_plant(plant, actor: ActorContext) -> None:
    if actor.auth_mode != "demo" and plant.is_synthetic:
        raise HTTPException(
            status_code=403,
            detail="Authenticated live-source feeds must target a non-synthetic plant.",
        )


@router.get("/events/jobs")
def list_event_ingest_jobs(
    status: Literal["queued", "processing", "retrying", "succeeded", "failed_terminal", "conflict_rejected"] | None = Query(default=None),
    source_domain: Literal["utilities", "energy", "workforce", "ehs"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return list_ingest_jobs(
        db,
        plant_id=plant_id,
        status=status,
        source_domain=source_domain,
        page=page,
        page_size=page_size,
    )


@router.get("/events/jobs/{job_id}")
def get_event_ingest_job(
    job_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    job = db.get(EventIngestJob, job_id)
    if not job or job.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Event ingest job not found in selected plant")
    plant = get_plant(db, plant_id)
    return serialize_ingest_job(job, plant.timezone)


@router.get("/events/scheduled-jobs")
def list_scheduled_jobs(
    status: Literal["queued", "processing", "completed", "failed_terminal", "cancelled"] | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    filters = [ScheduledJob.plant_id == plant_id]
    if status:
        filters.append(ScheduledJob.status == status)
    total = db.scalar(select(func.count(ScheduledJob.id)).where(*filters)) or 0
    jobs = db.scalars(
        select(ScheduledJob)
        .where(*filters)
        .order_by(desc(ScheduledJob.run_at_utc), desc(ScheduledJob.created_at_utc))
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    timezone = get_plant(db, plant_id).timezone
    return {
        "plant_id": plant_id,
        "page": page,
        "page_size": page_size,
        "total": total,
        "jobs": [
            {
                "id": job.id,
                "case_id": job.case_id,
                "work_action_id": job.work_action_id,
                "job_type": job.job_type,
                "status": job.status,
                "run_at_local": to_plant_local_iso(job.run_at_utc, timezone),
                "attempts": job.attempts,
                "max_attempts": job.max_attempts,
                "last_error_category": job.last_error_category,
                "created_at_local": to_plant_local_iso(job.created_at_utc, timezone),
                "completed_at_local": to_plant_local_iso(job.completed_at_utc, timezone),
            }
            for job in jobs
        ],
    }


@router.get("/events/sources")
def list_source_events(
    source_domain: Literal["utilities", "energy", "workforce", "ehs", "production"] | None = Query(default=None),
    status: Literal["accepted", "suppressed_duplicate", "sequence_conflict", "stale_sequence", "conflict_rejected", "stale_rejected", "blocked_loop"] | None = Query(default=None),
    idempotency_key: str | None = Query(default=None, min_length=1, max_length=160),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    filters = [SourceEvent.plant_id == plant_id]
    if source_domain:
        filters.append(SourceEvent.source_domain == source_domain)
    if status:
        filters.append(SourceEvent.dedupe_status == status)
    if idempotency_key is not None:
        filters.append(SourceEvent.idempotency_key == idempotency_key)
    total = db.scalar(select(func.count(SourceEvent.id)).where(*filters)) or 0
    events = db.scalars(
        select(SourceEvent)
        .where(*filters)
        .order_by(desc(SourceEvent.received_at_utc), desc(SourceEvent.id))
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    tz = get_plant(db, plant_id).timezone
    return {
        "plant_id": plant_id,
        "page": page,
        "page_size": page_size,
        "total": total,
        "events": [
            {
                "id": event.id,
                "source_domain": event.source_domain,
                "event_type": event.event_type,
                "source_id": event.source_id,
                "source_sequence": event.source_sequence,
                "schema_version": event.schema_version,
                "quality_status": event.quality_status,
                "dedupe_status": event.dedupe_status,
                "dedupe_of_event_id": event.dedupe_of_event_id,
                "idempotency_key": event.idempotency_key,
                "payload_hash": event.payload_hash,
                "received_at_local": to_plant_local_iso(event.received_at_utc, tz),
                "occurred_at_local": to_plant_local_iso(event.occurred_at_utc, tz),
                "case_id": event.case_id,
                "rejection_reason": (event.payload or {}).get("rejection_reason") or (event.payload or {}).get("reason"),
                "is_synthetic": event.is_synthetic,
            }
            for event in events
        ],
    }


@router.post("/events/production")
def ingest_production_event(
    body: ProductionContextEventRequest,
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Accept timestamped MES line/order state and re-run verification for affected open cases."""
    require_ingestion_scope(actor, "production")
    _reject_live_feed_to_synthetic_plant(get_plant(db, plant_id), actor)
    try:
        result = ingest_production_context_event(db, plant_id=plant_id, body=body, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**result, "advisory_only": True, "physical_control_writes": False}


@router.post("/integrations/imports/production-csv")
def import_production_csv(
    csv_text: str = Body(..., media_type="text/csv"),
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Validate and import a bounded MES CSV through the same source-event path as live webhooks."""
    require_ingestion_scope(actor, "production")
    _reject_live_feed_to_synthetic_plant(get_plant(db, plant_id), actor)
    if len(csv_text.encode("utf-8")) > 2_000_000:
        raise HTTPException(status_code=413, detail="Production CSV must be 2 MB or smaller.")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    allowed_columns = {
        "source_id", "source_sequence", "schema_version", "source_ts_utc", "idempotency_key", "line_id",
        "status", "units_per_hour_actual", "output_factor", "status_reason", "order_code", "completed_qty",
        "order_urgency_tier",
    }
    headers = reader.fieldnames or []
    required = {"source_id", "source_ts_utc", "idempotency_key", "line_id"}
    if len(headers) != len(set(headers)) or not required.issubset(headers):
        raise HTTPException(
            status_code=422,
            detail="CSV requires unique headers including source_id, source_ts_utc, idempotency_key, and line_id.",
        )
    extra_headers = sorted(set(headers) - allowed_columns)
    if extra_headers:
        raise HTTPException(status_code=422, detail=f"Unsupported CSV column(s): {', '.join(extra_headers)}.")

    parsed_rows: list[ProductionContextEventRequest] = []
    errors: list[str] = []
    event_rows = 0
    for row_number, raw in enumerate(reader, start=2):
        if not raw or all(not str(value or "").strip() for value in raw.values()):
            continue
        event_rows += 1
        if event_rows > 100:
            raise HTTPException(status_code=413, detail="Production CSV supports at most 100 events per import.")
        if None in raw or any(raw.get(header) is None for header in headers):
            errors.append(f"row {row_number}: column_count_mismatch")
            continue
        row = {key: (value.strip() if isinstance(value, str) and value.strip() else None) for key, value in raw.items()}
        if row.get("source_sequence") is None:
            row.pop("source_sequence", None)
        if row.get("schema_version") is None:
            row.pop("schema_version", None)
        try:
            parsed_rows.append(ProductionContextEventRequest.model_validate(row))
        except Exception as exc:
            errors.append(f"row {row_number}: {type(exc).__name__}")
    if errors:
        raise HTTPException(status_code=422, detail={"invalid_rows": errors[:20], "error_count": len(errors)})
    if not parsed_rows:
        raise HTTPException(status_code=422, detail="CSV contains no production events.")

    current_time = utcnow()
    if any(
        ensure_utc(row.source_ts_utc) > current_time + timedelta(seconds=30)
        or ensure_utc(row.source_ts_utc) < current_time - timedelta(hours=24)
        for row in parsed_rows
    ):
        raise HTTPException(status_code=422, detail="All source timestamps must be within the accepted 24-hour lateness window.")
    lines = {
        line.id: line
        for line in db.scalars(
            select(ProductionLine).where(
                ProductionLine.plant_id == plant_id,
                ProductionLine.id.in_({row.line_id for row in parsed_rows}),
            )
        ).all()
    }
    if any(row.line_id not in lines for row in parsed_rows):
        raise HTTPException(status_code=422, detail="CSV contains a line that is not configured for the selected plant.")
    order_codes = {row.order_code for row in parsed_rows if row.order_code}
    if order_codes:
        valid_orders = {
            (order.line_id, order.order_code)
            for order in db.scalars(
                select(ProductionOrder).where(
                    ProductionOrder.plant_id == plant_id,
                    ProductionOrder.order_code.in_(order_codes),
                )
            ).all()
        }
        if any(row.order_code and (row.line_id, row.order_code) not in valid_orders for row in parsed_rows):
            raise HTTPException(status_code=422, detail="CSV contains an order code that is not configured for its line.")

    results = []
    for prod_row in parsed_rows:
        try:
            result = ingest_production_context_event(db, plant_id=plant_id, body=prod_row, actor=actor)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        results.append({"line_id": prod_row.line_id, "idempotency_key": prod_row.idempotency_key, **result})
    return {
        "plant_id": plant_id,
        "received": len(parsed_rows),
        "accepted": sum(result.get("status") == "accepted" for result in results),
        "rejected_or_duplicate": sum(result.get("status") != "accepted" for result in results),
        "results": results,
        "advisory_only": True,
        "physical_control_writes": False,
    }


@router.post("/integrations/cmms/work-requests/{action_id}/draft")
def prepare_cmms_work_request_draft(
    action_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Prepare an idempotent CMMS draft from an approved SmartPlant action; no external write is performed."""
    action = db.get(WorkAction, action_id)
    case = db.get(IncidentCase, action.case_id) if action else None
    if not action or not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Work action not found for selected plant.")
    assert_can_execute(actor.role, action.domain, db=db, plant_id=plant_id, action_kind=action.restricted_action_type or action.action_kind)
    if action.status != "Assigned":
        raise HTTPException(status_code=409, detail="Only approved and assigned actions can be prepared for CMMS.")
    approval = db.scalar(
        select(ApprovalRecord)
        .where(ApprovalRecord.action_id == action.id, ApprovalRecord.status == "Approved")
        .order_by(desc(ApprovalRecord.decided_at_utc))
    )
    if (
        action.requires_approval
        and (not approval or not approval.plan_snapshot_hash or approval.plan_snapshot_hash != _action_plan_snapshot_hash(action))
    ):
        raise HTTPException(status_code=409, detail="Current action plan has no matching action-bound approval.")

    _acquire_xact_lock(db, "cmms_work_request", action.id)
    existing = db.scalar(select(CmmsWorkRequestDraft).where(CmmsWorkRequestDraft.work_action_id == action.id))
    if existing:
        return {
            "draft_id": existing.id,
            "status": existing.status,
            "work_action_id": action.id,
            "payload": existing.payload,
            "idempotent_replay": True,
            "external_submission": False,
        }

    payload = {
        "plant_id": plant_id,
        "case_code": case.case_code,
        "work_request_code": action.action_code,
        "title": action.title,
        "description": action.description,
        "asset_id": action.asset_id,
        "line_id": action.line_id,
        "priority": case.priority_rank_label,
        "owner_role": action.owner_role,
        "owner_name": action.owner_name,
        "due_utc": action.due_utc.isoformat() if action.due_utc else None,
        "evidence_ids": list(action.evidence_ids or []),
        "requires_approval": action.requires_approval,
        "restricted_action_type": action.restricted_action_type,
        "approval_id": approval.id if approval else None,
        "approval_policy_version": approval.policy_version if approval else None,
    }
    draft = CmmsWorkRequestDraft(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        case_id=case.id,
        work_action_id=action.id,
        status="prepared",
        payload=payload,
        prepared_by_role=actor.role,
        prepared_by_name=actor.actor_name,
        created_at_utc=utcnow(),
    )
    db.add(draft)
    db.commit()
    return {
        "draft_id": draft.id,
        "status": draft.status,
        "work_action_id": action.id,
        "payload": payload,
        "idempotent_replay": False,
        "external_submission": False,
    }


@router.post("/integrations/cmms/work-requests/{action_id}/submit")
def request_cmms_work_request_submission(
    action_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Explicitly enqueue one approved work request for the configured CMMS route."""
    action = db.get(WorkAction, action_id)
    case = db.get(IncidentCase, action.case_id) if action else None
    if not action or not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Work action not found for selected plant.")
    assert_can_execute(actor.role, action.domain, db=db, plant_id=plant_id, action_kind=action.restricted_action_type or action.action_kind)
    draft = db.scalar(select(CmmsWorkRequestDraft).where(CmmsWorkRequestDraft.work_action_id == action.id))
    if not draft:
        raise HTTPException(status_code=404, detail="Prepare the approved CMMS draft before requesting submission.")
    if draft.status != "prepared":
        return {
            "draft_id": draft.id,
            "status": draft.status,
            "response_code": draft.response_code,
            "error_category": draft.error_category,
            "idempotent_replay": True,
            "automatic_retries": False,
        }
    if action.status != "Assigned":
        raise HTTPException(status_code=409, detail="Only approved and assigned actions can be submitted to CMMS.")
    if case.is_synthetic or action.is_synthetic:
        raise HTTPException(status_code=409, detail="Synthetic development actions cannot be submitted to an external CMMS.")
    approval = db.scalar(
        select(ApprovalRecord)
        .where(ApprovalRecord.action_id == action.id, ApprovalRecord.status == "Approved")
        .order_by(desc(ApprovalRecord.decided_at_utc))
    )
    if action.requires_approval and (
        not approval
        or not approval.plan_snapshot_hash
        or approval.plan_snapshot_hash != _action_plan_snapshot_hash(action)
    ):
        raise HTTPException(status_code=409, detail="Current action plan has no matching action-bound approval.")

    route = db.get(PlantCmmsRoute, plant_id)
    settings = get_settings()
    if not settings.enable_external_cmms or not route or not route.enabled:
        raise HTTPException(status_code=503, detail="External CMMS submission is not enabled for the selected plant.")
    secret = os.environ.get(route.bearer_token_env_var, "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="CMMS bearer token is unavailable in the API environment.")

    _acquire_xact_lock(db, "cmms_work_request", action.id)
    draft = db.scalar(
        select(CmmsWorkRequestDraft)
        .where(CmmsWorkRequestDraft.work_action_id == action.id)
        .with_for_update()
    )
    if not draft:
        raise HTTPException(status_code=404, detail="CMMS draft no longer exists.")
    if draft.status != "prepared":
        return {"draft_id": draft.id, "status": draft.status, "idempotent_replay": True, "automatic_retries": False}
    draft.status = "queued"
    draft.submitted_by_role = actor.role
    draft.submitted_by_name = actor.actor_name
    draft.submission_requested_at_utc = utcnow()
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        case_id=case.id,
        kind="cmms_submission_requested",
        message=f"Explicit CMMS submission requested for approved action {action.action_code}.",
        details={"draft_id": draft.id, "action_id": action.id, "route_host": urlparse(route.endpoint_url).hostname},
    )
    append_case_event(
        db,
        case,
        event_kind="cmms_submission_queued",
        to_status=case.status,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"CMMS draft {draft.id} was explicitly queued for external submission.",
        details={"draft_id": draft.id, "action_id": action.id},
        at_utc=draft.submission_requested_at_utc,
    )
    live_bus.emit_durable(
        db,
        event_type="cmms_submission_queued",
        plant_id=plant_id,
        case_id=case.id,
        data={"draft_id": draft.id, "action_id": action.id},
    )
    db.commit()
    return {
        "draft_id": draft.id,
        "status": draft.status,
        "submission_requested_at_utc": draft.submission_requested_at_utc.isoformat(),
        "idempotent_replay": False,
        "automatic_retries": False,
    }


@router.post("/integrations/cmms/work-requests/{action_id}/retry")
def retry_known_failed_cmms_submission(
    action_id: str,
    body: CmmsResubmissionRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Explicitly retry only a known-unsent CMMS failure; ambiguous and rejected outcomes remain terminal."""
    action = db.get(WorkAction, action_id)
    case = db.get(IncidentCase, action.case_id) if action else None
    if not action or not case or case.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Work action not found for selected plant.")
    assert_can_execute(actor.role, action.domain, db=db, plant_id=plant_id, action_kind=action.restricted_action_type or action.action_kind)
    if case.is_synthetic or action.is_synthetic:
        raise HTTPException(status_code=409, detail="Synthetic development actions cannot be submitted to an external CMMS.")
    draft = db.scalar(select(CmmsWorkRequestDraft).where(CmmsWorkRequestDraft.work_action_id == action.id))
    if not draft:
        raise HTTPException(status_code=404, detail="CMMS draft not found for action.")
    retryable_categories = {
        "bearer_token_unavailable",
        "invalid_endpoint_url",
        "endpoint_host_allowlist_not_configured",
        "endpoint_host_not_allowed",
        "connection_failed",
        "route_missing",
    }
    if draft.status != "failed" or draft.error_category not in retryable_categories:
        raise HTTPException(status_code=409, detail="Only known-unsent failures can be manually retried; unknown and rejected receipts are terminal.")
    if action.status != "Assigned":
        raise HTTPException(status_code=409, detail="Only currently assigned actions can be resubmitted to CMMS.")
    approval = db.scalar(
        select(ApprovalRecord)
        .where(ApprovalRecord.action_id == action.id, ApprovalRecord.status == "Approved")
        .order_by(desc(ApprovalRecord.decided_at_utc))
    )
    if action.requires_approval and (
        not approval
        or not approval.plan_snapshot_hash
        or approval.plan_snapshot_hash != _action_plan_snapshot_hash(action)
    ):
        raise HTTPException(status_code=409, detail="Current action plan has no matching action-bound approval.")
    settings = get_settings()
    route = db.get(PlantCmmsRoute, plant_id)
    if not settings.enable_external_cmms or not route or not route.enabled:
        raise HTTPException(status_code=503, detail="External CMMS submission is not enabled for the selected plant.")
    endpoint = urlparse(route.endpoint_url)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.hostname.lower() not in settings.cmms_allowed_hosts_list:
        raise HTTPException(status_code=503, detail="Configured CMMS endpoint is not valid under the current host allow-list.")
    if not os.environ.get(route.bearer_token_env_var, "").strip():
        raise HTTPException(status_code=503, detail="CMMS bearer token is unavailable in the API environment.")

    _acquire_xact_lock(db, "cmms_work_request", action.id)
    draft = db.scalar(
        select(CmmsWorkRequestDraft)
        .where(CmmsWorkRequestDraft.work_action_id == action.id)
        .with_for_update()
    )
    if not draft or draft.status != "failed" or draft.error_category not in retryable_categories:
        raise HTTPException(status_code=409, detail="CMMS receipt changed and is no longer retryable.")
    prior_error = draft.error_category
    draft.status = "queued"
    draft.error_category = None
    draft.response_code = None
    draft.submitted_by_role = actor.role
    draft.submitted_by_name = actor.actor_name
    draft.submission_requested_at_utc = utcnow()
    log_audit(
        db,
        plant_id=plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="cmms_submission_retry_requested",
        message=f"Manual CMMS resubmission requested for action {action.action_code}: {body.reason}",
        details={"draft_id": draft.id, "prior_error_category": prior_error},
    )
    append_case_event(
        db,
        case,
        event_kind="cmms_submission_retry_queued",
        to_status=case.status,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"CMMS draft {draft.id} was manually requeued after a known-unsent failure.",
        details={"draft_id": draft.id, "prior_error_category": prior_error, "reason": body.reason},
        at_utc=draft.submission_requested_at_utc,
    )
    live_bus.emit_durable(
        db,
        event_type="cmms_submission_retry_queued",
        plant_id=plant_id,
        case_id=case.id,
        data={"draft_id": draft.id, "action_id": action.id},
    )
    db.commit()
    return {"draft_id": draft.id, "status": draft.status, "prior_error_category": prior_error, "automatic_retries": False}


@router.post("/integrations/imports/telemetry-csv")
def import_telemetry_csv(
    csv_text: str = Body(..., media_type="text/csv"),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Import bounded historian samples through the durable utilities event queue."""
    _reject_live_feed_to_synthetic_plant(get_plant(db, plant_id), actor)
    if len(csv_text.encode("utf-8")) > 2_000_000:
        raise HTTPException(status_code=413, detail="Telemetry CSV must be 2 MB or smaller.")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    headers = reader.fieldnames or []
    required = {"source_id", "source_ts_utc", "idempotency_key", "sensor_id", "value", "quality_flag"}
    allowed = required | {"source_sequence", "schema_version"}
    if len(headers) != len(set(headers)) or not required.issubset(headers):
        raise HTTPException(
            status_code=422,
            detail="Telemetry CSV requires unique headers for source_id, source_ts_utc, idempotency_key, sensor_id, value, and quality_flag.",
        )
    extra_headers = sorted(set(headers) - allowed)
    if extra_headers:
        raise HTTPException(status_code=422, detail=f"Unsupported CSV column(s): {', '.join(extra_headers)}.")

    parsed: list[UtilityInjectRequest] = []
    errors: list[str] = []
    idem_keys: set[str] = set()
    event_rows = 0
    for row_number, raw in enumerate(reader, start=2):
        if not raw or all(not str(value or "").strip() for value in raw.values()):
            continue
        event_rows += 1
        if event_rows > 100:
            raise HTTPException(status_code=413, detail="Telemetry CSV supports at most 100 samples per import.")
        if None in raw or any(raw.get(header) is None for header in headers):
            errors.append(f"row {row_number}: column_count_mismatch")
            continue
        row = {key: value.strip() if isinstance(value, str) else value for key, value in raw.items()}
        try:
            item = UtilityInjectRequest.model_validate(
                {
                    **row,
                    "values": [float(row["value"])],
                    "source_ts_utc": row["source_ts_utc"],
                    "source_id": row["source_id"],
                    "idempotency_key": row["idempotency_key"],
                }
            )
            if not item.source_id or not item.idempotency_key:
                raise ValueError("source_id and idempotency_key are required")
            if item.idempotency_key in idem_keys:
                raise ValueError("duplicate idempotency key in file")
            idem_keys.add(item.idempotency_key)
            parsed.append(item)
        except Exception as exc:
            errors.append(f"row {row_number}: {type(exc).__name__}")
    if errors:
        raise HTTPException(status_code=422, detail={"invalid_rows": errors[:20], "error_count": len(errors)})
    if not parsed:
        raise HTTPException(status_code=422, detail="CSV contains no telemetry samples.")

    current_time = utcnow()
    if any(
        row.source_ts_utc is None
        or ensure_utc(row.source_ts_utc) > current_time + timedelta(seconds=30)
        or ensure_utc(row.source_ts_utc) < current_time - timedelta(hours=24)
        for row in parsed
    ):
        raise HTTPException(status_code=422, detail="All source timestamps must be within the accepted 24-hour lateness window.")
    sensor_ids = {row.sensor_id for row in parsed}
    tags = {
        tag.id: tag
        for tag in db.scalars(
            select(TagMapping).where(TagMapping.plant_id == plant_id, TagMapping.id.in_(sensor_ids))
        ).all()
    }
    if set(tags) != sensor_ids:
        raise HTTPException(status_code=422, detail="CSV contains a sensor not configured for the selected plant.")
    if any(tags[row.sensor_id].connector_id for row in parsed):
        raise HTTPException(status_code=409, detail="CSV cannot write a sensor already owned by a live OPC UA connector.")

    plant = get_plant(db, plant_id)
    results = []
    for util_row in parsed:
        tag = tags[util_row.sensor_id]
        if util_row.source_ts_utc is None:
            raise HTTPException(status_code=422, detail="All source timestamps must be within the accepted 24-hour lateness window.")
        ts = ensure_utc(util_row.source_ts_utc)
        synthetic = plant.is_synthetic and actor.is_synthetic_role_switch
        payload = {
            "sensor_id": util_row.sensor_id,
            "values": util_row.values,
            "quality_flag": util_row.quality_flag,
            "age_offset_s": 0,
            "write_telemetry": True,
            "event_ts_utc": ts.isoformat(),
            "source_metadata": _source_metadata(
                util_row,
                fallback_source=f"{tag.source_protocol}:{tag.id}",
                source_ts_utc=ts,
                is_synthetic=synthetic,
            ),
        }
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="utilities",
            event_type="UTILITY_SIGNAL_CHECK",
            idempotency_key=util_row.idempotency_key or "",
            request_payload=payload,
            actor=actor,
            now_utc=current_time,
        )
        results.append({"sensor_id": util_row.sensor_id, "idempotency_key": util_row.idempotency_key, "job_id": job.id, "created": created, "conflict": is_conflict})
    db.commit()
    return {
        "plant_id": plant_id,
        "received": len(parsed),
        "queued": sum(bool(item["created"]) for item in results),
        "duplicates": sum(not item["created"] and not item["conflict"] for item in results),
        "conflicts": sum(bool(item["conflict"]) for item in results),
        "results": results,
        "processing": "durable utilities event queue",
        "physical_control_writes": False,
    }


@router.post("/events/utility")
def inject_utility_event(
    body: UtilityInjectRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> Any:
    require_ingestion_scope(actor, "utilities")
    tag = db.get(TagMapping, body.sensor_id)
    # Keep the documented demo alias usable across synthetic plants whose tag IDs
    # are plant-prefixed. Explicit unknown sensor IDs still fail closed.
    if not tag and body.sensor_id == "S-AC-01-press":
        tag = db.scalar(
            select(TagMapping).where(
                TagMapping.plant_id == plant_id,
                TagMapping.metric_key == "press",
                TagMapping.connector_id.is_(None),
            )
        )
    if not tag or tag.plant_id != plant_id:
        raise HTTPException(status_code=404, detail=f"Sensor '{body.sensor_id}' not found for plant {plant_id}")
    plant = get_plant(db, plant_id)
    if not plant.is_synthetic and body.age_offset_s != 0:
        raise HTTPException(status_code=422, detail="age_offset_s is available only for synthetic scenarios.")
    received_at = utcnow()
    if not plant.is_synthetic and (body.source_ts_utc is None or not body.idempotency_key):
        raise HTTPException(status_code=422, detail="Live utility intake requires source_ts_utc and idempotency_key.")
    now = ensure_utc(body.source_ts_utc or _sim_now(db, plant_id))
    ev_ts = now + timedelta(seconds=len(body.values) - 1)
    idem = body.idempotency_key or f"manual-{plant_id}-{body.sensor_id}-{int(ev_ts.timestamp())}"
    metadata = _source_metadata(
        body, fallback_source=f"{tag.source_protocol}:{tag.id}", source_ts_utc=body.source_ts_utc,
        is_synthetic=plant.is_synthetic,
    )
    burst = {"values": body.values, "quality_flag": body.quality_flag, "age_offset_s": body.age_offset_s}
    payload = {"sensor_id": tag.id, **burst, "event_ts_utc": ev_ts.isoformat(),
               "source_metadata": metadata, "write_telemetry": True}
    _acquire_xact_lock(db, "source_event", f"{plant_id}:utilities:{idem}")
    existing = find_claimed_source_event(db, plant_id, "utilities", idem)
    if existing and existing.payload_hash == source_payload_hash({"sensor_id": tag.id, **metadata, "telemetry": burst}):
        return replay_source_result(existing)
    if existing:
        raise HTTPException(status_code=409, detail="Source key already exists with a different payload.")
    queued = find_ingest_job(db, plant_id, "utilities", idem)
    if queued:
        if queued.payload_hash != ingest_job_hash(plant_id, "utilities", "UTILITY_SIGNAL_CHECK", payload):
            return _conflict_job_response(queued, plant.timezone)
        return _accepted_job_response(queued, plant.timezone, created=False)
    if body.source_ts_utc is not None:
        future_skew, max_age = _source_window(db, plant_id, "utilities", synthetic_age=timedelta(hours=24))
        _check_source_time(now, received_at, max_age=max_age, future_skew=future_skew)
        _check_source_time(ev_ts, received_at, max_age=max_age, future_skew=future_skew)
    if async_mode:
        job, created, is_conflict = enqueue_event_job(
            db, plant_id=plant_id, source_domain="utilities", event_type="UTILITY_SIGNAL_CHECK",
            idempotency_key=idem, request_payload=payload, actor=actor, now_utc=received_at,
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)
    try:
        return process_utility_sensor_event(
            db, sensor_id=tag.id, idempotency_key=idem, now_utc=ev_ts,
            actor=actor, plant_id=plant_id, telemetry=burst,
            source_metadata={**metadata, "server_received_at_utc": received_at.isoformat()},
        )
    except EventKeyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/energy/overview")
def energy_overview(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    tz = plant.timezone
    now_utc = _sim_now(db, plant_id)
    ov = compute_energy_overview(db, now_utc, plant_id=plant_id)
    return {
        "plant_id": plant_id,
        "currency_code": plant.currency_code,
        "currency_symbol": plant.currency_symbol,
        "current_tariff": ov["current_tariff"],
        "line_sec": ov["line_sec"],
        "power_factor": ov["power_factor"],
        "mv_records": [
            {
                "id": m.id,
                "mv_code": m.mv_code,
                "case_id": m.case_id,
                "line_id": m.line_id,
                "asset_id": m.asset_id,
                "measure_type": m.measure_type,
                "est_kwh": m.est_kwh,
                "est_cost": m.est_cost,
                "baseline_kwh": m.baseline_kwh,
                "baseline_sec": m.baseline_sec,
                "post_action_kwh": m.post_action_kwh,
                "post_action_units": m.post_action_units,
                "measured_savings_kwh": m.measured_savings_kwh,
                "measured_savings": m.measured_savings,
                "quality_passed": m.quality_passed,
                "boundary_supported": m.boundary_supported,
                "status": m.status,
                "rejection_reason": m.rejection_reason,
                "methodology": m.methodology,
                "window_start_local": to_plant_local_iso(m.window_start_utc, tz),
                "window_end_local": to_plant_local_iso(m.window_end_utc, tz),
                "evaluated_at_local": to_plant_local_iso(m.evaluated_at_utc, tz),
            }
            for m in ov["mv_records"]
        ],
    }


@router.get("/energy/detect")
def detect_energy(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Read-only deterministic energy opportunity detection from configured evidence."""
    return detect_energy_opportunities(db, _sim_now(db, plant_id), plant_id=plant_id)


@router.post("/energy/mv/{mv_id}/evaluate")
def evaluate_mv_endpoint(
    mv_id: str,
    force_insufficient_window: bool = False,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        mv = evaluate_energy_mv(
            db,
            mv_id=mv_id,
            now_utc=_sim_now(db, plant_id),
            force_insufficient_window=force_insufficient_window,
            trigger_kind="direct_mv_evaluation",
            expected_plant_id=plant_id,
        )
        parent_case = db.get(IncidentCase, mv.case_id)
        if not parent_case or parent_case.plant_id != plant_id:
            raise ValueError(f"M&V record '{mv_id}' not found for plant {plant_id}")
        recalculate_case_impact_ledger(db, case=parent_case, now_utc=_sim_now(db, plant_id))
        live_bus.emit_durable(
            db,
            event_type="mv_evaluated",
            data={"plant_id": plant_id, "mv_code": mv.mv_code, "status": mv.status, "case_id": mv.case_id},
            plant_id=plant_id,
            case_id=mv.case_id,
        )
        db.commit()
        return {
            "mv_code": mv.mv_code,
            "status": mv.status,
            "rejection_reason": mv.rejection_reason,
            "measured_savings_kwh": mv.measured_savings_kwh,
        }
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/energy/trigger")
def trigger_energy_case(
    body: EnergyTriggerRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    """Unified, idempotent Energy domain entry point (ToU shift / air leak / PF / standby)."""
    plant = get_plant(db, plant_id)
    received_at = utcnow()
    if body.source_ts_utc is not None:
        future_skew, max_age = _source_window(db, plant_id, "energy", synthetic_age=timedelta(hours=24))
        _check_source_time(body.source_ts_utc, received_at, max_age=max_age, future_skew=future_skew)
    now = ensure_utc(body.source_ts_utc or _sim_now(db, plant_id))
    source_metadata = _source_metadata(body, fallback_source="energy_api", source_ts_utc=body.source_ts_utc, is_synthetic=plant.is_synthetic)
    idem = body.idempotency_key or f"energy-{plant_id}-{body.measure_type}-{body.line_id or body.asset_id}-{int(now.timestamp())}"
    if async_mode:
        if body.line_id:
            line = db.get(ProductionLine, body.line_id)
            if not line or line.plant_id != plant_id:
                raise HTTPException(status_code=400, detail=f"Line '{body.line_id}' does not belong to plant '{plant_id}'")
        if body.asset_id:
            asset = db.get(UtilityAsset, body.asset_id)
            if not asset or asset.plant_id != plant_id:
                raise HTTPException(status_code=400, detail=f"Asset '{body.asset_id}' does not belong to plant '{plant_id}'")
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="energy",
            event_type=f"ENERGY_{body.measure_type.upper()}",
            idempotency_key=idem,
            request_payload={
                "measure_type": body.measure_type,
                "line_id": body.line_id,
                "asset_id": body.asset_id,
                "event_ts_utc": now.isoformat(),
                "source_metadata": source_metadata,
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        res = process_energy_event(
            db,
            measure_type=body.measure_type,
            line_id=body.line_id,
            asset_id=body.asset_id,
            idempotency_key=idem,
            actor=actor,
            now_utc=now,
            plant_id=plant_id,
            source_metadata={**source_metadata, "server_received_at_utc": received_at.isoformat()},
        )
    except EventKeyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("case_id"):
        return res
    case = db.get(IncidentCase, res["case_id"])
    if not case:
        raise HTTPException(status_code=500, detail="Energy case persistence failed")
    detail = serialize_case_detail(db, case, plant.timezone)
    detail["event_status"] = res["status"]
    if "original_result" in res:
        detail["original_result"] = res["original_result"]
    return detail


@router.get("/workforce/overview")
def workforce_overview(
    shift_id: str | None = None,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    now = _sim_now(db, plant_id)
    target_shift = shift_id or current_shift_for_time(db, now, plant_id=plant_id)
    lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id).order_by(ProductionLine.id)).all()
    all_active_employees = db.scalars(
        select(Employee).where(Employee.plant_id == plant_id, Employee.is_active.is_(True)).order_by(Employee.id)
    ).all()
    employees = [employee for employee in all_active_employees if employee.is_synthetic == plant.is_synthetic]
    shifts = db.scalars(select(Shift).where(Shift.plant_id == plant_id)).all()

    staffing = []
    for line in lines:
        present = [
            e
            for e in employees
            if e.shift_id == target_shift and e.line_id == line.id and not e.on_leave and not e.absent and not e.weekly_off
        ]
        gap = max(0, line.required_crew - len(present))
        staffing.append(
            {
                "line_id": line.id,
                "line_name": line.name,
                "required": line.required_crew,
                "present": len(present),
                "gap": gap,
            }
        )

    plant_case_ids = {
        c.id
        for c in db.scalars(select(IncidentCase).where(IncidentCase.plant_id == plant_id)).all()
        if c.is_synthetic == plant.is_synthetic
    }
    recent_evals = (
        db.scalars(
            select(WorkforceCandidateEval)
            .where(WorkforceCandidateEval.case_id.in_(plant_case_ids))
            .order_by(desc(WorkforceCandidateEval.evaluated_at_utc), desc(WorkforceCandidateEval.eligible))
            .limit(30)
        ).all()
        if plant_case_ids
        else []
    )

    return {
        "plant_id": plant_id,
        "currency_code": plant.currency_code,
        "currency_symbol": plant.currency_symbol,
        "target_shift": target_shift,
        "roster_provenance": {
            "active_total": len(all_active_employees),
            "live_source_rows": sum(not employee.is_synthetic for employee in all_active_employees),
            "synthetic_rows": sum(employee.is_synthetic for employee in all_active_employees),
        },
        "shifts": [{"id": s.id, "name": s.name, "label": s.label} for s in shifts],
        "staffing": staffing,
        "candidate_evals": [
            {
                "employee_id": w.employee_id,
                "employee_name": w.employee_name,
                "employee_role": w.employee_role,
                "case_id": w.case_id,
                "required_skill": w.required_skill,
                "eligible": w.eligible,
                "rank_score": w.rank_score,
                "est_ot_cost": w.est_ot_cost,
                "reasons": w.reasons,
                "excluded_reasons": w.excluded_reasons,
                "selected_for_action": w.selected_for_action,
            }
            for w in recent_evals
        ],
        "employees_sample": [
            {
                "id": e.id,
                "name": e.name,
                "role": e.role,
                "department": e.department,
                "shift_id": e.shift_id,
                "line_id": e.line_id,
                "employment_type": e.employment_type,
                "vendor_id": e.vendor_id,
                "ot_week_hours": e.ot_week_hours,
                "hours_since_last_shift": e.hours_since_last_shift,
                "weekly_off": e.weekly_off,
                "on_leave": e.on_leave,
                "absent": e.absent,
                "is_synthetic": e.is_synthetic,
            }
            for e in employees[:60]
        ],
        "workforce_risk": assess_workforce_staffing_risk(
            db,
            plant_id=plant_id,
            now_utc=now,
            shift_id=target_shift,
        ),
    }


@router.get("/workforce/analytics")
def workforce_analytics(
    start_date: date | None = None,
    end_date: date | None = None,
    interval: Literal["day", "month", "year"] = "month",
    shift_id: str | None = None,
    line_id: str | None = None,
    vendor_id: str | None = None,
    employment_type: Literal["direct", "contractor"] | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Plant-scoped workforce analytics over the available roster and event records."""
    now = _sim_now(db, plant_id)
    result = compute_workforce_analytics(
        db,
        plant_id=plant_id,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
        shift_id=shift_id,
        line_id=line_id,
        vendor_id=vendor_id,
        employment_type=employment_type,
        page=page,
        page_size=page_size,
        reference_now_utc=now,
    )
    if result.get("status") == "disabled":
        return result
    active_employees = db.scalars(
        select(Employee).where(Employee.plant_id == plant_id, Employee.is_active.is_(True))
    ).all()
    result["roster_provenance"] = {
        "active_total": len(active_employees),
        "live_source_rows": sum(not employee.is_synthetic for employee in active_employees),
        "synthetic_rows": sum(employee.is_synthetic for employee in active_employees),
    }
    return result


@router.get("/workforce/candidates")
def search_workforce_candidates(
    skill: str = "Compressor Maintenance",
    shift_id: str | None = None,
    line_id: str | None = None,
    need_loto: bool = True,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    now = _sim_now(db, plant_id)
    sh = shift_id or current_shift_for_time(db, now, plant_id=plant_id)
    eligible, excluded = evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=sh,
        target_line_id=line_id,
        need_loto=need_loto,
        persist=False,
        plant_id=plant_id,
    )
    return {
        "plant_id": plant_id,
        "shift": sh,
        "required_skill": skill,
        "eligible": [c.__dict__ for c in eligible],
        "excluded": [c.__dict__ for c in excluded[:25]],
    }


@router.post("/workforce/absence")
def report_workforce_absence(
    body: WorkforceAbsenceRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    """Unified, idempotent Workforce domain entry point: report an operator absent and open a cover case."""
    plant = get_plant(db, plant_id)
    now = ensure_utc(body.event_ts_utc or body.source_ts_utc or _sim_now(db, plant_id))
    source_metadata = _source_metadata(body, fallback_source=body.source_system, source_ts_utc=body.event_ts_utc or body.source_ts_utc, is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch)
    idem = body.idempotency_key or f"wf-absence-{plant_id}-{body.employee_id}-{int(now.timestamp())}"
    if async_mode:
        emp = db.get(Employee, body.employee_id)
        if not emp or emp.plant_id != plant_id or not emp.is_active:
            raise HTTPException(status_code=404, detail=f"Active employee '{body.employee_id}' not found in plant '{plant_id}'")
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="workforce",
            event_type="workforce_absence",
            idempotency_key=idem,
            request_payload={
                "employee_id": body.employee_id,
                "reason": body.reason,
                "source_system": body.source_system,
                "planned": body.planned,
                "category": body.category,
                "event_ts_utc": now.isoformat(),
                "source_metadata": source_metadata,
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        res = process_workforce_absence_event(
            db,
            employee_id=body.employee_id,
            reason=body.reason,
            idempotency_key=idem,
            actor=actor,
            now_utc=now,
            plant_id=plant_id,
            source_system=body.source_system,
            planned=body.planned,
            category=body.category,
            source_metadata=source_metadata,
        )
    except EventKeyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404 if "not found" in str(exc).lower() else 400, detail=str(exc)) from exc
    if not res.get("case_id"):
        return res
    case = db.get(IncidentCase, res["case_id"])
    if not case:
        raise HTTPException(status_code=500, detail="Workforce case persistence failed")
    detail = serialize_case_detail(db, case, plant.timezone)
    detail["event_status"] = res["status"]
    return detail


@router.post("/workforce/events")
def ingest_workforce_change_event(
    body: WorkforceChangeEventRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> Any:
    """
    Plant-scoped, idempotent workforce change and recovery event endpoint for:
    - absence
    - separation
    - vendor_capacity_change
    - return_from_absence
    - vendor_recovery
    Recalculates affected shift/line coverage and opens or reassesses cases when thresholds change.
    """
    plant = get_plant(db, plant_id)
    require_ingestion_scope(actor, "workforce")
    _reject_live_feed_to_synthetic_plant(plant, actor)
    default_now = ensure_utc(_sim_now(db, plant_id))
    if async_mode:
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="workforce",
            event_type="workforce_change",
            idempotency_key=body.idempotency_key,
            request_payload={
                "payload": body.model_dump(mode="json"),
                "default_now_utc": default_now.isoformat(),
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        res = process_workforce_change_event(
            db,
            payload=body,
            actor=actor,
            default_now_utc=default_now,
            plant_id=plant_id,
        )
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if "not found" in msg.lower() else 400, detail=msg) from exc
    if res.get("case_id"):
        case = db.get(IncidentCase, res["case_id"])
        if case:
            res["case"] = serialize_case_detail(db, case, plant.timezone)
    if res.get("outcome") == "conflict":
        return JSONResponse(status_code=409, content=res)
    return res


@router.get("/ehs/incidents")
def list_ehs_incidents(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    tz = plant.timezone
    rows = db.scalars(
        select(EhsIncident).where(EhsIncident.plant_id == plant_id).order_by(desc(EhsIncident.reported_at_utc))
    ).all()
    return {
        "plant_id": plant_id,
        "monitoring_mode": "Human-reported incidents; no live CCTV monitoring is used",
        "incidents": [
            {
                "id": r.id,
                "ehs_code": r.ehs_code,
                "case_id": r.case_id,
                "reported_by_role": r.reported_by_role,
                "reported_by_name": r.reported_by_name,
                "zone_id": r.zone_id,
                "line_id": r.line_id,
                "incident_type": r.incident_type,
                "report_classification": classify_report(r.incident_type, r.description),
                "severity": r.severity,
                "description": r.description,
                "emergency_procedure_ref": r.emergency_procedure_ref,
                "hazard_cleared": r.hazard_cleared,
                "capa_status": r.capa_status,
                "capa_notes": r.capa_notes,
                "evidence_ids": r.evidence_ids,
                "reported_at_local": to_plant_local_iso(r.reported_at_utc, tz),
                "cleared_at_local": to_plant_local_iso(r.cleared_at_utc, tz),
                "is_synthetic": r.is_synthetic,
            }
            for r in rows
        ],
    }


@router.get("/ehs/permits")
def list_permit_statuses(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Show the read-only site permit mirror with freshness; never return an AI clearance."""
    plant = get_plant(db, plant_id)
    rows = db.scalars(
        select(PermitToWorkStatus)
        .where(PermitToWorkStatus.plant_id == plant_id)
        .order_by(desc(PermitToWorkStatus.source_updated_at_utc))
    ).all()
    now = ensure_utc(utcnow())
    return {
        "plant_id": plant_id,
        "integration_mode": "read_only_site_permit_status",
        "safety_clearance_asserted": False,
        "hazard_clearance_performed": False,
        "permits": [
            {
                "permit_id": row.permit_id,
                "case_id": row.case_id,
                "zone_id": row.zone_id,
                "line_id": row.line_id,
                "permit_type": row.permit_type,
                "status": row.status,
                "source_reference": row.source_reference,
                "source_updated_local": to_plant_local_iso(row.source_updated_at_utc, plant.timezone),
                "expires_at_utc": row.expires_at_utc.isoformat() if row.expires_at_utc else None,
                "expiry_elapsed": ensure_utc(row.expires_at_utc) <= now if row.expires_at_utc else None,
                "asset_id": row.asset_id,
                "loto_state": row.loto_state,
                "loto_observed_at_utc": row.loto_observed_at_utc.isoformat() if row.loto_observed_at_utc else None,
                "received_local": to_plant_local_iso(row.received_at_utc, plant.timezone),
                "fresh": -30 <= (now - ensure_utc(row.source_updated_at_utc)).total_seconds() <= 300,
                "is_synthetic": row.is_synthetic,
            }
            for row in rows
        ],
    }


@router.post("/ehs/incidents")
def report_ehs_incident(
    body: EhsReportRequest,
    async_mode: bool = Query(default=False),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> Any:
    if async_mode:
        plant = get_plant(db, plant_id)
        zone = db.get(Zone, body.zone_id)
        if not zone or zone.plant_id != plant_id:
            raise HTTPException(status_code=400, detail=f"Zone '{body.zone_id}' not found in plant '{plant_id}'")
        now = ensure_utc(body.source_ts_utc or _sim_now(db, plant_id))
        source_metadata = _source_metadata(body, fallback_source="ehs_portal", source_ts_utc=body.source_ts_utc, is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch)
        idem = body.idempotency_key or f"ehs-{plant_id}-{body.zone_id}-{body.incident_type}-{int(now.timestamp())}"
        job, created, is_conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="ehs",
            event_type="SAFETY_EMERGENCY" if body.severity == "Critical" else "SAFETY_HAZARD",
            idempotency_key=idem,
            request_payload={
                "zone_id": body.zone_id,
                "incident_type": body.incident_type,
                "severity": body.severity,
                "description": body.description,
                "event_ts_utc": now.isoformat(),
                "source_metadata": source_metadata,
            },
            actor=actor,
            now_utc=utcnow(),
        )
        if is_conflict:
            return _conflict_job_response(job, plant.timezone)
        if created:
            db.commit()
        return _accepted_job_response(job, plant.timezone, created=created)

    try:
        case = open_ehs_human_case(
            db,
            zone_id=body.zone_id,
            incident_type=body.incident_type,
            severity=body.severity,
            description=body.description,
            actor=actor,
            now_utc=ensure_utc(body.source_ts_utc or _sim_now(db, plant_id)),
            plant_id=plant_id,
            idempotency_key=body.idempotency_key,
            source_metadata=_source_metadata(
                body,
                fallback_source="ehs_portal",
                source_ts_utc=body.source_ts_utc,
                is_synthetic=get_plant(db, plant_id).is_synthetic and actor.is_synthetic_role_switch,
            ),
        )
        plant = get_plant(db, plant_id)
        return serialize_case_detail(db, case, plant.timezone)
    except EventKeyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ehs/panel/events")
def ingest_read_only_ehs_panel_event(
    body: EhsPanelEventRequest,
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> JSONResponse:
    """Queue read-only fire-panel alarm/fault signals; normal signals never clear an EHS hazard."""
    plant = get_plant(db, plant_id)
    require_ingestion_scope(actor, "ehs")
    if actor.auth_mode not in {"oidc", "service_account"} or plant.is_synthetic:
        raise HTTPException(status_code=403, detail="Panel event intake requires an authenticated live-plant identity.")
    if actor.role not in {"Production Line Supervisor", "Plant Manager"}:
        raise HTTPException(status_code=403, detail="Production Line Supervisor or Plant Manager role required for panel event intake.")
    zone = db.get(Zone, body.zone_id)
    if not zone or zone.plant_id != plant_id:
        raise HTTPException(status_code=400, detail=f"Zone '{body.zone_id}' not found in plant '{plant_id}'.")

    received_at = utcnow()
    future_skew, max_age = _source_window(db, plant_id, "panel", synthetic_age=timedelta(minutes=5))
    _check_source_time(body.source_ts_utc, received_at, max_age=max_age, future_skew=future_skew)
    severity = {"alarm": "Critical", "fault": "High", "supervisory": "Medium"}[body.signal_kind]
    incident_type = {
        "alarm": "Fire panel alarm",
        "fault": "Fire panel fault",
        "supervisory": "Fire panel supervisory signal",
    }[body.signal_kind]
    source_metadata = _source_metadata(
        body,
        fallback_source=f"fire_panel:{body.panel_id}",
        source_ts_utc=body.source_ts_utc,
        is_synthetic=False,
    )
    job, created, is_conflict = enqueue_event_job(
        db,
        plant_id=plant_id,
        source_domain="ehs",
        event_type="SAFETY_EMERGENCY" if severity == "Critical" else "SAFETY_HAZARD",
        idempotency_key=body.idempotency_key,
        request_payload={
            "zone_id": body.zone_id,
            "incident_type": incident_type,
            "severity": severity,
            "description": f"Panel {body.panel_id} reported {body.signal_kind}: {body.message}",
            "event_ts_utc": ensure_utc(body.source_ts_utc).isoformat(),
            "source_metadata": {**source_metadata, "panel_id": body.panel_id, "signal_kind": body.signal_kind},
        },
        actor=actor,
        now_utc=utcnow(),
    )
    if is_conflict:
        return _conflict_job_response(job, plant.timezone)
    if created:
        db.commit()
    return _accepted_job_response(job, plant.timezone, created=created)


@router.post("/ehs/panel/heartbeat")
def ingest_read_only_ehs_panel_heartbeat(
    body: EhsPanelHeartbeatRequest,
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Record fire-panel connectivity only; this pulse is never a normal/clear signal."""
    plant = get_plant(db, plant_id)
    require_ingestion_scope(actor, "ehs")
    if actor.auth_mode not in {"oidc", "service_account"} or plant.is_synthetic:
        raise HTTPException(status_code=403, detail="Panel heartbeat intake requires an authenticated live-plant identity.")
    if actor.role not in {"Production Line Supervisor", "Plant Manager"}:
        raise HTTPException(status_code=403, detail="Production Line Supervisor or Plant Manager role required for panel heartbeat intake.")
    zone = db.get(Zone, body.zone_id)
    if not zone or zone.plant_id != plant_id:
        raise HTTPException(status_code=400, detail=f"Zone '{body.zone_id}' not found in plant '{plant_id}'.")
    received_at = utcnow()
    source_ts = ensure_utc(body.source_ts_utc)
    if source_ts > received_at + timedelta(seconds=30):
        raise HTTPException(status_code=422, detail="Panel heartbeat timestamp is too far in the future.")
    if source_ts < received_at - timedelta(minutes=5):
        raise HTTPException(status_code=422, detail="Panel heartbeat is older than the five-minute delivery window.")
    _acquire_xact_lock(db, "ehs_panel_heartbeat", f"{plant_id}:{body.panel_id}")
    current = db.scalar(
        select(EhsPanelHeartbeat).where(
            EhsPanelHeartbeat.plant_id == plant_id,
            EhsPanelHeartbeat.panel_id == body.panel_id,
        )
    )
    if current and current.idempotency_key == body.idempotency_key:
        same_payload = (
            current.zone_id == body.zone_id
            and current.reported_state == body.reported_state
            and current.source_id == body.source_id
            and current.source_sequence == body.source_sequence
            and ensure_utc(current.source_ts_utc) == source_ts
        )
        if not same_payload:
            raise HTTPException(status_code=409, detail="Panel heartbeat idempotency key was reused with a different payload.")
        return {"status": "duplicate", "panel_id": current.panel_id, "last_seen_at_utc": ensure_utc(current.last_seen_at_utc).isoformat(), "safety_clearance_asserted": False}
    if current and current.zone_id != body.zone_id:
        raise HTTPException(status_code=409, detail="Panel zone assignment changed; update the configured panel mapping before sending heartbeat.")
    if current and current.source_id == body.source_id and current.source_sequence is not None and body.source_sequence is not None and body.source_sequence <= current.source_sequence:
        raise HTTPException(status_code=409, detail="Panel heartbeat sequence is not newer than the last accepted sequence.")
    if current and source_ts <= ensure_utc(current.source_ts_utc):
        raise HTTPException(status_code=409, detail="Out-of-order panel heartbeat rejected.")

    state_changed = current is None or current.reported_state != body.reported_state
    if current is None:
        current = EhsPanelHeartbeat(
            id=str(uuid.uuid4()), plant_id=plant_id, panel_id=body.panel_id, zone_id=body.zone_id,
            reported_state=body.reported_state, source_id=body.source_id, source_sequence=body.source_sequence,
            idempotency_key=body.idempotency_key, source_ts_utc=source_ts, last_seen_at_utc=received_at,
        )
        db.add(current)
    else:
        current.reported_state = body.reported_state
        current.source_id = body.source_id
        current.source_sequence = body.source_sequence
        current.idempotency_key = body.idempotency_key
        current.source_ts_utc = source_ts
        current.last_seen_at_utc = received_at
        if body.reported_state == "connected":
            current.connectivity_alerted_at_utc = None
    if state_changed:
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            actor_issuer=actor.issuer,
            actor_subject=actor.subject,
            kind="ehs_panel_connectivity_change",
            message=f"Read-only panel {body.panel_id} connectivity state is {body.reported_state}.",
            details={"panel_id": body.panel_id, "zone_id": body.zone_id, "reported_state": body.reported_state, "source_id": body.source_id},
            at_utc=received_at,
        )
        live_bus.emit_durable(
            db,
            event_type="ehs_panel_connectivity_changed",
            data={"plant_id": plant_id, "panel_id": body.panel_id, "zone_id": body.zone_id, "reported_state": body.reported_state},
            plant_id=plant_id,
        )
    db.commit()
    return {
        "status": "recorded",
        "panel_id": body.panel_id,
        "zone_id": body.zone_id,
        "reported_state": body.reported_state,
        "last_seen_at_utc": received_at.isoformat(),
        "safety_clearance_asserted": False,
        "hazard_clearance_performed": False,
    }


def _assert_independent_clearer(actor: ActorContext, action: WorkAction, approval: ApprovalRecord) -> None:
    identity = (actor.issuer, actor.subject)
    if actor.auth_mode != "oidc" or not all(identity):
        raise HTTPException(status_code=403, detail="Live clearance requires a verified human identity.")
    prior_identities = {
        (action.requested_by_issuer, action.requested_by_subject),
        (action.started_by_issuer, action.started_by_subject),
        (action.completed_by_issuer, action.completed_by_subject),
        (approval.decided_by_issuer, approval.decided_by_subject),
    }
    if any(not all(pair) for pair in prior_identities):
        raise HTTPException(status_code=409, detail="Reporter, executor and approver identities must be recorded.")
    if identity in prior_identities:
        raise HTTPException(status_code=403, detail="The clearer must be independent of the reporter, executor and approver.")


@router.post("/ehs/incidents/{ehs_id}/clear")
def clear_ehs_incident(
    ehs_id: str,
    body: EhsClearanceRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    inc = db.get(EhsIncident, ehs_id)
    if not inc or inc.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="EHS incident not found for plant")
    policy = db.scalar(select(PlantActionPolicy).where(
        PlantActionPolicy.plant_id == plant_id,
        PlantActionPolicy.action_kind == "ehs_hazard_clearance",
        PlantActionPolicy.is_current.is_(True),
    ))
    if not policy or policy.tier != 4 or not policy.approver_roles or not policy.executor_roles:
        raise HTTPException(status_code=409, detail="Current tier-4 EHS clearance policy with approver and executor roles is required.")
    assert_can_execute(actor.role, "ehs", db=db, plant_id=plant_id, action_kind="ehs_hazard_clearance")
    if actor.role not in set(policy.approver_roles):
        raise HTTPException(status_code=403, detail="EHS clearance requires a role authorized by the current clearance policy.")
    if not inc.case_id:
        raise HTTPException(status_code=409, detail="EHS incident has no approval-bound case.")
    case = db.scalar(select(IncidentCase).where(
        IncidentCase.id == inc.case_id, IncidentCase.plant_id == plant_id,
    ).with_for_update())
    if not case:
        raise HTTPException(status_code=409, detail="EHS incident has no approval-bound case.")
    db.refresh(inc, with_for_update=True)
    if inc.hazard_cleared:
        raise HTTPException(status_code=409, detail="This incident already has a recorded clearance.")
    action = db.scalar(select(WorkAction).where(
        WorkAction.case_id == inc.case_id,
        WorkAction.domain == "ehs",
        WorkAction.recommendation_id == f"REC-{case.case_code}-EHS-{inc.ehs_code}",
        WorkAction.restricted_action_type == "ehs_hazard_clearance",
        WorkAction.requires_approval.is_(True),
        WorkAction.status == "Completed",
    ).order_by(desc(WorkAction.created_at_utc)))
    approval = None
    if action:
        approval = db.scalar(select(ApprovalRecord).where(
            ApprovalRecord.action_id == action.id,
            ApprovalRecord.status == "Approved",
            ApprovalRecord.restricted_action_type == "ehs_hazard_clearance",
            ApprovalRecord.policy_version == policy.version,
        ).order_by(desc(ApprovalRecord.decided_at_utc)))
    if (
        not action or not approval or not approval.plan_snapshot_hash
        or approval.plan_snapshot_hash != _action_plan_snapshot_hash(
            action, exclude_evidence_ids={body.reinspection_reference}
        )
    ):
        raise HTTPException(status_code=409, detail="A current action-bound human approval is required before EHS clearance.")
    if not inc.is_synthetic:
        _assert_independent_clearer(actor, action, approval)
    commitment = db.scalar(select(ActionCommitment).where(ActionCommitment.work_action_id == action.id))
    if (
        not commitment
        or commitment.status != "Completed"
        or (commitment.completion_evidence or "").strip().casefold() != body.capa_reference.strip().casefold()
    ):
        raise HTTPException(status_code=409, detail="CAPA reference must match the completed action's recorded completion evidence.")
    reinspection = db.scalar(select(EvidenceRef).where(
        EvidenceRef.evidence_code == body.reinspection_reference,
        EvidenceRef.case_id == inc.case_id,
        EvidenceRef.evidence_type == "WORK_LOG",
        EvidenceRef.quality_flag == "good",
    ))
    if (
        not reinspection
        or body.reinspection_reference not in (action.evidence_ids or [])
        or (not inc.is_synthetic and reinspection.is_synthetic)
        or body.capa_reference.strip().casefold() not in (reinspection.description or "").casefold()
    ):
        raise HTTPException(status_code=409, detail="Reinspection reference must identify good-quality, live work evidence attached to this completed action.")
    if not inc.is_synthetic:
        setting = get_threshold_map(db, plant_id).get("ehs_reinspection_max_age_seconds")
        max_age = setting.value_num if setting else None
        if max_age is None or not valid_numeric_config("ehs_reinspection_max_age_seconds", max_age):
            raise HTTPException(status_code=409, detail="Configure the live EHS reinspection freshness limit.")
        if not reinspection_allows_clearance(
            db, incident=inc, action=action, work_evidence_id=body.reinspection_reference,
            now_utc=utcnow(), max_age_seconds=max_age,
        ):
            raise HTTPException(
                status_code=409,
                detail="Live clearance requires a current passed reinspection citing the same completed CAPA evidence.",
            )
    permit_scope = [PermitToWorkStatus.case_id == inc.case_id, PermitToWorkStatus.zone_id == inc.zone_id]
    if inc.line_id:
        permit_scope.append(PermitToWorkStatus.line_id == inc.line_id)
    permits = db.scalars(select(PermitToWorkStatus).where(
        PermitToWorkStatus.plant_id == plant_id,
        or_(*permit_scope),
    )).all()
    if permits and not body.permit_reference:
        raise HTTPException(status_code=409, detail="A correlated site permit exists; provide its permit_id for clearance validation.")
    if body.permit_reference:
        matching_permit = next((row for row in permits if row.permit_id == body.permit_reference), None)
        if not matching_permit:
            raise HTTPException(status_code=409, detail="Permit reference is not correlated to this incident.")
    for permit in permits:
        permit_age = (ensure_utc(utcnow()) - ensure_utc(permit.source_updated_at_utc)).total_seconds()
        if (
            permit.status not in {"closed", "cancelled"}
            or not -30 <= permit_age <= PERMIT_STATUS_MAX_AGE_SECONDS
            or (not inc.is_synthetic and permit.is_synthetic)
        ):
            raise HTTPException(status_code=409, detail="A correlated permit is active, stale, future-dated, or synthetic for a live incident.")
    now = _sim_now(db, plant_id)
    inc.hazard_cleared = True
    inc.capa_status = "Closed"
    inc.capa_notes = body.notes or f"CAPA {body.capa_reference}; reinspection {body.reinspection_reference}."
    inc.clearance_capa_reference = body.capa_reference
    inc.reinspection_evidence_reference = body.reinspection_reference
    inc.permit_reference = body.permit_reference
    inc.cleared_by_issuer = actor.issuer
    inc.cleared_by_subject = actor.subject
    inc.cleared_at_utc = ensure_utc(now)
    inc.evidence_ids = list(dict.fromkeys([*(inc.evidence_ids or []), body.reinspection_reference]))
    log_audit(db, plant_id=plant_id, case_id=inc.case_id, actor_role=actor.role, actor_name=actor.actor_name,
              actor_issuer=actor.issuer, actor_subject=actor.subject, kind="ehs_clearance",
              message=f"EHS incident {inc.ehs_code} cleared with CAPA and reinspection evidence references.",
              details={"capa_reference": body.capa_reference, "reinspection_reference": body.reinspection_reference,
                       "permit_reference": body.permit_reference})
    live_bus.emit_durable(
        db,
        event_type="ehs_cleared",
        data={"plant_id": plant_id, "ehs_code": inc.ehs_code, "case_id": inc.case_id},
        plant_id=plant_id,
        case_id=inc.case_id,
    )
    db.commit()
    return {"ehs_code": inc.ehs_code, "hazard_cleared": True, "capa_status": "Closed",
            "capa_reference": inc.clearance_capa_reference,
            "reinspection_reference": inc.reinspection_evidence_reference}


@router.get("/handovers")
def list_handovers(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    plant = get_plant(db, plant_id)
    tz = plant.timezone
    rows = db.scalars(
        select(ShiftHandover).where(ShiftHandover.plant_id == plant_id).order_by(desc(ShiftHandover.created_at_utc))
    ).all()
    return [
        {
            "id": h.id,
            "plant_id": h.plant_id,
            "handover_code": h.handover_code,
            "from_shift": h.from_shift,
            "to_shift": h.to_shift,
            "prepared_by_role": h.prepared_by_role,
            "prepared_by_name": h.prepared_by_name,
            "unresolved_cases": h.unresolved_cases,
            "pending_mv_records": h.pending_mv_records,
            "open_ehs_items": h.open_ehs_items,
            "readiness_score": h.readiness_score,
            "readiness_notes": h.readiness_notes,
            "draft_summary": h.draft_summary,
            "summary_source": h.summary_source,
            "acknowledged_at_utc": h.acknowledged_at_utc.isoformat() if h.acknowledged_at_utc else None,
            "created_at_local": to_plant_local_iso(h.created_at_utc, tz),
        }
        for h in rows
    ]


@router.post("/handovers")
def create_handover(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    ho = generate_shift_handover(db, actor=actor, now_utc=_sim_now(db, plant_id), plant_id=plant_id)
    plant = get_plant(db, plant_id)
    return {
        "id": ho.id,
        "plant_id": ho.plant_id,
        "handover_code": ho.handover_code,
        "from_shift": ho.from_shift,
        "to_shift": ho.to_shift,
        "readiness_score": ho.readiness_score,
        "draft_summary": ho.draft_summary,
        "summary_source": ho.summary_source,
        "unresolved_cases": ho.unresolved_cases,
        "pending_mv_records": ho.pending_mv_records,
        "open_ehs_items": ho.open_ehs_items,
        "acknowledged_at_utc": None,
        "created_at_local": to_plant_local_iso(ho.created_at_utc, plant.timezone),
    }


@router.post("/handovers/{handover_code}/acknowledge")
def acknowledge_handover(
    handover_code: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    handover = db.scalar(select(ShiftHandover).where(ShiftHandover.handover_code == handover_code, ShiftHandover.plant_id == plant_id).with_for_update())
    if not handover:
        raise HTTPException(status_code=404, detail="Shift handover not found for plant.")
    if handover.acknowledged_at_utc is None:
        handover.acknowledged_at_utc = utcnow()
        handover.acknowledged_by_issuer = actor.issuer
        handover.acknowledged_by_subject = actor.subject or actor.actor_name
        log_audit(db, plant_id=plant_id, actor_role=actor.role, actor_name=actor.actor_name,
                  kind="handover_acknowledged", message=f"Acknowledged shift handover {handover.handover_code}.",
                  at_utc=handover.acknowledged_at_utc,
                  details={"handover_code": handover.handover_code, "issuer": actor.issuer, "subject": handover.acknowledged_by_subject})
        db.commit()
    return {"handover_code": handover.handover_code, "acknowledged_at_utc": handover.acknowledged_at_utc.isoformat(),
            "acknowledged_by_issuer": handover.acknowledged_by_issuer, "acknowledged_by_subject": handover.acknowledged_by_subject}
