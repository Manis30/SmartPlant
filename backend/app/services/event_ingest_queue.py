from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case as sa_case, desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import SessionLocal
from app.models import (
    AgentExecutionRun,
    EventIngestJob,
    IncidentCase,
    Plant,
    SourceEvent,
    WorkerHeartbeat,
)
from app.schemas.api import WorkforceChangeEventRequest
from app.services.agent_observability import (
    record_failed_agent_run_isolated,
    sanitize_failure_category,
)
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    _acquire_xact_lock,
    log_audit,
    open_ehs_human_case,
    process_energy_event,
    process_utility_sensor_event,
    process_workforce_absence_event,
    process_workforce_change_event,
)

DEFAULT_JOB_MAX_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 45
TERMINAL_STATUSES = {"succeeded", "failed_terminal", "conflict_rejected"}


def _canonical_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _sanitize_error_message(exc: Exception) -> str:
    msg = str(exc).strip()
    lowered = msg.lower()
    for secret_marker in ("ddci", "developer-token", "bearer ", "password", "secret"):
        if secret_marker in lowered:
            return f"{type(exc).__name__}: redacted error summary."
    return f"{type(exc).__name__}: {msg}"[:360] if msg else type(exc).__name__


def serialize_ingest_job(job: EventIngestJob, tz: str) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "plant_id": job.plant_id,
        "source_domain": job.source_domain,
        "event_type": job.event_type,
        "idempotency_key": job.idempotency_key,
        "status": job.status,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "available_at_utc": job.available_at_utc.isoformat(),
        "available_at_local": to_plant_local_iso(job.available_at_utc, tz),
        "locked_by": job.locked_by,
        "locked_until_utc": job.locked_until_utc.isoformat() if job.locked_until_utc else None,
        "last_error_category": job.last_error_category,
        "last_error_message": job.last_error_message,
        "source_event_id": job.source_event_id,
        "case_id": job.case_id,
        "agent_run_id": job.agent_run_id,
        "result_payload": job.result_payload,
        "received_at_utc": job.received_at_utc.isoformat(),
        "received_at_local": to_plant_local_iso(job.received_at_utc, tz),
        "started_at_utc": job.started_at_utc.isoformat() if job.started_at_utc else None,
        "completed_at_utc": job.completed_at_utc.isoformat() if job.completed_at_utc else None,
        "is_synthetic": job.is_synthetic,
    }


def ingest_job_hash(plant_id: str, domain: str, event_type: str, payload: dict[str, Any]) -> str:
    normalized = dict(payload)
    metadata = normalized.get("source_metadata")
    if isinstance(metadata, dict) and "source_ts_utc" in metadata and metadata["source_ts_utc"] is None:
        normalized.pop("event_ts_utc", None)
    return _canonical_hash({
        "plant_id": plant_id, "source_domain": domain, "event_type": event_type, "payload": normalized,
    })


def find_ingest_job(db: Session, plant_id: str, domain: str, key: str) -> EventIngestJob | None:
    return db.scalar(select(EventIngestJob).where(
        EventIngestJob.plant_id == plant_id,
        EventIngestJob.source_domain == domain,
        EventIngestJob.idempotency_key == key,
    ))


def enqueue_event_job(
    db: Session,
    *,
    plant_id: str,
    source_domain: str,
    event_type: str,
    idempotency_key: str,
    request_payload: dict[str, Any],
    actor: ActorContext,
    now_utc: datetime | None = None,
    max_attempts: int | None = None,
) -> tuple[EventIngestJob, bool, bool]:
    """
    Persist a durable PostgreSQL EventIngestJob cleanly with plant + domain + idempotency_key locking.
    Caller must commit before acknowledging acceptance.
    Returns (job, created, is_conflict).
    """
    _acquire_xact_lock(db, "ingest_job", f"{plant_id}:{source_domain}:{idempotency_key}")
    p_hash = ingest_job_hash(plant_id, source_domain, event_type, request_payload)
    existing = find_ingest_job(db, plant_id, source_domain, idempotency_key)
    if existing:
        if existing.payload_hash != p_hash:
            log_audit(
                db,
                plant_id=plant_id,
                actor_role=actor.role,
                actor_name=actor.actor_name,
                kind="ingest_job_conflict",
                case_id=existing.case_id,
                message=(
                    f"Async ingest key conflict for ({source_domain}, '{idempotency_key}') in {plant_id}: "
                    "existing durable job has a different payload."
                ),
                at_utc=ensure_utc(now_utc or utcnow()),
            )
            db.commit()
            return existing, False, True
        return existing, False, False

    now = ensure_utc(now_utc or utcnow())
    resolved_max = max_attempts if max_attempts is not None else get_settings().worker_max_attempts
    job = EventIngestJob(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        source_domain=source_domain,
        event_type=event_type,
        idempotency_key=idempotency_key,
        payload_hash=p_hash,
        request_payload=request_payload,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        status="queued",
        attempts=0,
        max_attempts=max(1, resolved_max),
        available_at_utc=now,
        received_at_utc=now,
        is_synthetic=bool((plant := db.get(Plant, plant_id)) and plant.is_synthetic and actor.is_synthetic_role_switch),
    )
    db.add(job)
    db.flush()
    return job, True, False


def claim_next_ingest_job(
    db: Session,
    *,
    worker_id: str,
    lease_seconds: int | None = None,
) -> tuple[EventIngestJob | None, bool]:
    """
    Atomically claim one due or lease-expired job using PostgreSQL FOR UPDATE SKIP LOCKED.
    Returns (claimed_job, marked_terminal_expired).
    """
    now = utcnow()
    stmt = (
        select(EventIngestJob)
        .where(
            or_(
                (EventIngestJob.status.in_(["queued", "retrying"]) & (EventIngestJob.available_at_utc <= now)),
                (
                    (EventIngestJob.status == "processing")
                    & EventIngestJob.locked_until_utc.is_not(None)
                    & (EventIngestJob.locked_until_utc < now)
                ),
            )
        )
        .order_by(EventIngestJob.available_at_utc.asc(), EventIngestJob.received_at_utc.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = db.scalar(stmt)
    if not job:
        return None, False

    was_interrupted = job.status == "processing"
    if was_interrupted and job.attempts >= job.max_attempts:
        job.status = "failed_terminal"
        job.locked_by = None
        job.locked_until_utc = None
        job.completed_at_utc = now
        job.last_error_category = "worker_lease_expired_max_attempts"
        job.last_error_message = "Worker lease expired after reaching maximum retry attempts."
        log_audit(
            db,
            plant_id=job.plant_id,
            actor_role="Ingest Worker",
            actor_name=worker_id,
            kind="ingest_failed_terminal",
            case_id=job.case_id,
            message=(
                f"Ingest job {job.id} ({job.source_domain}/{job.idempotency_key}) moved to failed_terminal "
                f"after worker interruption at {job.attempts}/{job.max_attempts} attempts."
            ),
            at_utc=now,
        )
        live_bus.emit_durable(
            db,
            event_type="ingest_job_updated",
            data={
                "plant_id": job.plant_id,
                "job_id": job.id,
                "source_domain": job.source_domain,
                "status": "failed_terminal",
                "error_category": job.last_error_category,
            },
            plant_id=job.plant_id,
            case_id=job.case_id,
            ingest_job_id=job.id,
        )
        db.commit()
        record_failed_agent_run_isolated(
            plant_id=job.plant_id,
            agent_name="IngestWorker",
            trigger_kind=f"queued_{job.source_domain}_event",
            started_at_utc=job.started_at_utc or now,
            case_id=job.case_id,
            exc=RuntimeError("Worker lease expired after maximum attempts"),
            summary=f"Durable ingest job {job.id} reached failed_terminal after interrupted lease.",
        )
        return None, True

    resolved_lease = lease_seconds if lease_seconds is not None else get_settings().worker_lease_seconds
    job.status = "processing"
    job.attempts += 1
    job.locked_by = worker_id
    job.locked_until_utc = now + timedelta(seconds=max(10, resolved_lease))
    job.started_at_utc = job.started_at_utc or now
    if was_interrupted:
        job.last_error_category = "worker_lease_recovered"
        job.last_error_message = "Recovered expired processing lease for bounded retry."
    db.commit()
    return job, False


def _resolve_linked_ids(
    db: Session,
    *,
    plant_id: str,
    source_domain: str,
    idempotency_key: str,
    explicit_case_id: str | None,
) -> tuple[str | None, str | None, str | None]:
    src = db.scalar(
        select(SourceEvent)
        .where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.source_domain == source_domain,
            SourceEvent.idempotency_key == idempotency_key,
            SourceEvent.dedupe_status == "accepted",
        )
        .order_by(desc(SourceEvent.occurred_at_utc))
        .limit(1)
    ) or db.scalar(
        select(SourceEvent)
        .where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.source_domain == source_domain,
            SourceEvent.idempotency_key == idempotency_key,
        )
        .order_by(SourceEvent.occurred_at_utc.asc())
        .limit(1)
    )
    src_id = src.id if src else None
    case_id = explicit_case_id or (src.case_id if src else None)

    run = None
    if src_id:
        run = db.scalar(
            select(AgentExecutionRun)
            .where(AgentExecutionRun.plant_id == plant_id, AgentExecutionRun.source_event_id == src_id)
            .order_by(desc(AgentExecutionRun.started_at_utc))
            .limit(1)
        )
    if not run and case_id:
        run = db.scalar(
            select(AgentExecutionRun)
            .where(AgentExecutionRun.plant_id == plant_id, AgentExecutionRun.case_id == case_id)
            .order_by(desc(AgentExecutionRun.started_at_utc))
            .limit(1)
        )
    return src_id, case_id, (run.id if run else None)


def _execute_domain_job(db: Session, job: EventIngestJob) -> dict[str, Any]:
    actor = ActorContext(
        job.actor_role,
        job.actor_name,
        job.plant_id,
        is_synthetic_role_switch=job.is_synthetic,
        auth_mode="demo" if job.is_synthetic else "integration",
        issuer=job.actor_issuer,
        subject=job.actor_subject,
        allowed_plant_ids=(job.plant_id,),
    )
    p = job.request_payload or {}

    if job.source_domain == "utilities":
        ev_ts = ensure_utc(datetime.fromisoformat(p["event_ts_utc"]))
        return process_utility_sensor_event(
            db,
            sensor_id=p["sensor_id"],
            idempotency_key=job.idempotency_key,
            now_utc=ev_ts,
            actor=actor,
            plant_id=job.plant_id,
            source_metadata={
                **(p.get("source_metadata") or {}),
                "server_received_at_utc": ensure_utc(job.received_at_utc).isoformat(),
            },
            telemetry={k: p[k] for k in ("values", "quality_flag", "age_offset_s")}
            if p.get("write_telemetry") else None,
        )

    if job.source_domain == "energy":
        ev_ts = ensure_utc(datetime.fromisoformat(p["event_ts_utc"]))
        return process_energy_event(
            db,
            measure_type=p["measure_type"],
            line_id=p.get("line_id"),
            asset_id=p.get("asset_id"),
            idempotency_key=job.idempotency_key,
            actor=actor,
            now_utc=ev_ts,
            plant_id=job.plant_id,
            source_metadata={**(p.get("source_metadata") or {}),
                             "server_received_at_utc": ensure_utc(job.received_at_utc).isoformat()},
        )

    if job.source_domain == "workforce":
        if job.event_type == "workforce_absence":
            ev_ts = ensure_utc(datetime.fromisoformat(p["event_ts_utc"]))
            return process_workforce_absence_event(
                db,
                employee_id=p["employee_id"],
                reason=p["reason"],
                idempotency_key=job.idempotency_key,
                actor=actor,
                now_utc=ev_ts,
                plant_id=job.plant_id,
                source_system=p.get("source_system", "api_absence_event"),
                planned=bool(p.get("planned", False)),
                category=p.get("category"),
                source_metadata=p.get("source_metadata"),
            )
        req = WorkforceChangeEventRequest.model_validate(p["payload"])
        default_now = ensure_utc(datetime.fromisoformat(p["default_now_utc"]))
        return process_workforce_change_event(
            db,
            payload=req,
            actor=actor,
            default_now_utc=default_now,
            plant_id=job.plant_id,
        )

    if job.source_domain == "ehs":
        ev_ts = ensure_utc(datetime.fromisoformat(p["event_ts_utc"]))
        source_metadata = p.get("source_metadata") or {}
        panel_id = source_metadata.get("panel_id")
        case = open_ehs_human_case(
            db,
            zone_id=p["zone_id"],
            incident_type=p["incident_type"],
            severity=p["severity"],
            description=p["description"],
            actor=actor,
            now_utc=ev_ts,
            plant_id=job.plant_id,
            idempotency_key=job.idempotency_key,
            source_metadata=source_metadata,
            human_reported=not bool(panel_id),
            reporter_role="Fire Panel Integration" if panel_id else None,
            reporter_name=f"Panel {panel_id}" if panel_id else None,
        )
        return {"status": "case_opened", "case_id": case.id, "case_code": case.case_code}

    raise ValueError(f"Unsupported ingest source_domain '{job.source_domain}'")


def process_claimed_ingest_job(job_id: str, *, worker_id: str = "ingest-worker-1") -> dict[str, Any]:
    """
    Execute a claimed EventIngestJob in its own DB session with deterministic retry vs terminal handling.
    Replays and retries preserve strict idempotency across cases, actions, approvals, notifications, and ledger rows.
    """
    with SessionLocal() as work_db:
        job_snapshot = work_db.get(EventIngestJob, job_id)
        if not job_snapshot:
            return {"status": "missing", "job_id": job_id}
        try:
            res = _execute_domain_job(work_db, job_snapshot)
        except ValueError as val_exc:
            # Deterministic validation/entity error is non-retryable -> terminal failure immediately
            cat = sanitize_failure_category(val_exc)
            err_msg = _sanitize_error_message(val_exc)
            with SessionLocal() as err_db:
                j = err_db.get(EventIngestJob, job_id)
                if j:
                    now = utcnow()
                    j.status = "failed_terminal"
                    j.locked_by = None
                    j.locked_until_utc = None
                    j.completed_at_utc = now
                    j.last_error_category = cat
                    j.last_error_message = err_msg
                    log_audit(
                        err_db,
                        plant_id=j.plant_id,
                        actor_role="Ingest Worker",
                        actor_name=worker_id,
                        kind="ingest_failed_terminal",
                        message=f"Job {j.id} ({j.source_domain}/{j.idempotency_key}) terminal validation failure: {cat}.",
                        at_utc=now,
                    )
                    live_bus.emit_durable(
                        err_db,
                        event_type="ingest_job_updated",
                        data={
                            "plant_id": j.plant_id,
                            "job_id": j.id,
                            "source_domain": j.source_domain,
                            "status": "failed_terminal",
                            "error_category": cat,
                        },
                        plant_id=j.plant_id,
                        case_id=j.case_id,
                        ingest_job_id=j.id,
                    )
                    err_db.commit()
            return {"status": "failed_terminal", "job_id": job_id, "error_category": cat}
        except Exception as exc:
            cat = sanitize_failure_category(exc)
            err_msg = _sanitize_error_message(exc)
            with SessionLocal() as retry_db:
                j = retry_db.get(EventIngestJob, job_id)
                if j:
                    now = utcnow()
                    j.locked_by = None
                    j.locked_until_utc = None
                    j.last_error_category = cat
                    j.last_error_message = err_msg
                    if j.attempts < j.max_attempts:
                        backoff_s = min(30, 2 ** j.attempts)
                        j.status = "retrying"
                        j.available_at_utc = now + timedelta(seconds=backoff_s)
                    else:
                        j.status = "failed_terminal"
                        j.completed_at_utc = now
                        log_audit(
                            retry_db,
                            plant_id=j.plant_id,
                            actor_role="Ingest Worker",
                            actor_name=worker_id,
                            kind="ingest_failed_terminal",
                            message=(
                                f"Job {j.id} ({j.source_domain}/{j.idempotency_key}) exhausted "
                                f"{j.attempts}/{j.max_attempts} attempts ({cat})."
                            ),
                            at_utc=now,
                        )
                        live_bus.emit_durable(
                            retry_db,
                            event_type="ingest_job_updated",
                            data={
                                "plant_id": j.plant_id,
                                "job_id": j.id,
                                "source_domain": j.source_domain,
                                "status": "failed_terminal",
                                "error_category": cat,
                            },
                            plant_id=j.plant_id,
                            case_id=j.case_id,
                            ingest_job_id=j.id,
                        )
                    retry_db.commit()
                    return {"status": j.status, "job_id": job_id, "error_category": cat}
            return {"status": "failed_terminal", "job_id": job_id, "error_category": cat}

    # Finalize durable job state in clean post-commit session without adding duplicate AgentExecutionRun rows
    with SessionLocal() as fin_db:
        j = fin_db.get(EventIngestJob, job_id)
        if not j:
            return res
        now = utcnow()
        explicit_case_id = res.get("case_id")
        src_id, resolved_case_id, run_id = _resolve_linked_ids(
            fin_db,
            plant_id=j.plant_id,
            source_domain=j.source_domain,
            idempotency_key=j.idempotency_key,
            explicit_case_id=explicit_case_id,
        )
        outcome_val = str(res.get("outcome") or res.get("status") or "succeeded")
        j.status = "conflict_rejected" if outcome_val == "conflict" else "succeeded"
        j.locked_by = None
        j.locked_until_utc = None
        j.completed_at_utc = now
        j.source_event_id = src_id
        j.case_id = resolved_case_id
        j.agent_run_id = run_id
        j.result_payload = {
            "outcome": outcome_val,
            "case_id": resolved_case_id,
            "case_code": res.get("case_code"),
            "source_event_id": src_id,
            "agent_run_id": run_id,
        }
        if j.status == "conflict_rejected":
            j.last_error_category = "idempotency_payload_conflict"
            j.last_error_message = str(res.get("detail") or "Payload/state conflict")[:360]
        else:
            j.last_error_category = None
            j.last_error_message = None
        live_bus.emit_durable(
            fin_db,
            event_type="ingest_job_updated",
            data={
                "plant_id": j.plant_id,
                "job_id": j.id,
                "source_domain": j.source_domain,
                "status": j.status,
                "outcome": outcome_val,
                "case_id": resolved_case_id,
                "case_code": res.get("case_code"),
            },
            plant_id=j.plant_id,
            case_id=resolved_case_id,
            source_event_id=src_id,
            ingest_job_id=j.id,
        )
        fin_db.commit()
        return {"status": j.status, "job_id": j.id, **j.result_payload}


def drain_ingest_queue_once(
    *,
    worker_id: str = "ingest-worker-1",
    batch_limit: int = 10,
    lease_seconds: int | None = None,
) -> tuple[int, int]:
    """Process up to batch_limit ready/recovered jobs synchronously; returns (processed_count, failed_count)."""
    processed = 0
    failed = 0
    for _ in range(max(1, batch_limit)):
        with SessionLocal() as claim_db:
            job, hit_terminal = claim_next_ingest_job(
                claim_db,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
            )
        if hit_terminal:
            processed += 1
            failed += 1
            continue
        if not job:
            break
        res = process_claimed_ingest_job(job.id, worker_id=worker_id)
        processed += 1
        if res.get("status") in {"failed_terminal", "retrying"}:
            failed += 1
    return processed, failed


def release_worker_leases(
    *,
    worker_id: str,
    job_ids: list[str] | None = None,
    reason: str = "worker_graceful_shutdown",
) -> int:
    """
    Safely release active processing leases owned by worker_id during graceful shutdown
    so another live worker can immediately pick them up without losing a retry attempt.
    """
    now = utcnow()
    released = 0
    with SessionLocal() as rel_db:
        stmt = (
            select(EventIngestJob)
            .where(
                EventIngestJob.status == "processing",
                EventIngestJob.locked_by == worker_id,
            )
            .with_for_update(skip_locked=True)
        )
        if job_ids:
            stmt = stmt.where(EventIngestJob.id.in_(job_ids))
        for j in rel_db.scalars(stmt).all():
            j.status = "retrying"
            j.attempts = max(0, j.attempts - 1)
            j.locked_by = None
            j.locked_until_utc = None
            j.available_at_utc = now
            j.last_error_category = sanitize_failure_category(reason)
            j.last_error_message = "Released safely during graceful worker shutdown for immediate re-claim."
            released += 1
        rel_db.commit()
    return released


def upsert_worker_heartbeat(
    *,
    worker_id: str,
    process_role: str,
    status: str,
    concurrency: int,
    poll_interval_seconds: float,
    lease_seconds: int,
    max_attempts: int,
    jobs_processed_delta: int = 0,
    jobs_failed_delta: int = 0,
    last_error_category: str | None = None,
) -> None:
    """Record a sanitized liveness heartbeat in PostgreSQL for operator/readiness visibility."""
    now = utcnow()
    safe_cat = sanitize_failure_category(last_error_category) if last_error_category else None
    with SessionLocal() as hb_db:
        row = hb_db.get(WorkerHeartbeat, worker_id)
        if not row:
            row = WorkerHeartbeat(
                worker_id=worker_id[:64],
                process_role=process_role[:24],
                status=status[:24],
                concurrency=concurrency,
                poll_interval_seconds=poll_interval_seconds,
                lease_seconds=lease_seconds,
                max_attempts=max_attempts,
                jobs_processed=max(0, jobs_processed_delta),
                jobs_failed=max(0, jobs_failed_delta),
                last_error_category=safe_cat,
                started_at_utc=now,
                last_heartbeat_at_utc=now,
                stopped_at_utc=now if status == "stopped" else None,
            )
            hb_db.add(row)
        else:
            row.process_role = process_role[:24]
            row.status = status[:24]
            row.concurrency = concurrency
            row.poll_interval_seconds = poll_interval_seconds
            row.lease_seconds = lease_seconds
            row.max_attempts = max_attempts
            row.jobs_processed = max(0, row.jobs_processed + jobs_processed_delta)
            row.jobs_failed = max(0, row.jobs_failed + jobs_failed_delta)
            if safe_cat is not None:
                row.last_error_category = safe_cat
            elif status == "running" and jobs_processed_delta > 0 and jobs_failed_delta == 0:
                row.last_error_category = None
            row.last_heartbeat_at_utc = now
            row.stopped_at_utc = now if status == "stopped" else None
        hb_db.commit()


def get_worker_health_summary(db: Session) -> dict[str, Any]:
    """Return sanitized liveness summary of registered EventIngestJob workers."""
    settings = get_settings()
    now = utcnow()
    stale_after_s = max(30, int(3 * settings.worker_heartbeat_interval_seconds))
    rows = db.scalars(
        select(WorkerHeartbeat).order_by(desc(WorkerHeartbeat.last_heartbeat_at_utc)).limit(25)
    ).all()
    items = []
    active_count = 0
    for r in rows:
        age_s = max(0, int((now - ensure_utc(r.last_heartbeat_at_utc)).total_seconds()))
        is_active = r.status in {"running", "draining"} and age_s <= stale_after_s
        if is_active:
            active_count += 1
        items.append(
            {
                "worker_id": r.worker_id,
                "process_role": r.process_role,
                "status": r.status if (r.status == "stopped" or age_s <= stale_after_s) else "stale",
                "active": is_active,
                "concurrency": r.concurrency,
                "poll_interval_seconds": r.poll_interval_seconds,
                "lease_seconds": r.lease_seconds,
                "max_attempts": r.max_attempts,
                "jobs_processed": r.jobs_processed,
                "jobs_failed": r.jobs_failed,
                "last_error_category": r.last_error_category,
                "heartbeat_age_seconds": age_s,
                "last_heartbeat_at_utc": ensure_utc(r.last_heartbeat_at_utc).isoformat(),
                "stopped_at_utc": ensure_utc(r.stopped_at_utc).isoformat() if r.stopped_at_utc else None,
            }
        )
    queue_row = db.execute(
        select(
            func.count(EventIngestJob.id).label("total"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status.in_(["queued", "retrying"]), 1), else_=0)), 0).label("pending"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "failed_terminal", 1), else_=0)), 0).label("dead_letters"),
            func.coalesce(func.sum(sa_case(((EventIngestJob.status == "processing") & (EventIngestJob.locked_until_utc < now), 1), else_=0)), 0).label("expired_leases"),
        )
    ).one()
    return {
        "active_workers": active_count,
        "stale_threshold_seconds": stale_after_s,
        "workers": items,
        "queue": {
            "total_jobs": int(queue_row.total or 0),
            "pending_jobs": int(queue_row.pending or 0),
            "dead_letters": int(queue_row.dead_letters or 0),
            "expired_leases": int(queue_row.expired_leases or 0),
            "observed_at_utc": now.isoformat(),
        },
    }


def list_ingest_jobs(
    db: Session,
    *,
    plant_id: str,
    status: str | None = None,
    source_domain: str | None = None,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise ValueError(f"Plant '{plant_id}' not found")
    tz = plant.timezone

    filters = [EventIngestJob.plant_id == plant_id]
    if status:
        filters.append(EventIngestJob.status == status)
    if source_domain:
        filters.append(EventIngestJob.source_domain == source_domain)

    summary_row = db.execute(
        select(
            func.count(EventIngestJob.id).label("total"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "queued", 1), else_=0)), 0).label("queued"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "processing", 1), else_=0)), 0).label("processing"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "retrying", 1), else_=0)), 0).label("retrying"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "succeeded", 1), else_=0)), 0).label("succeeded"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "failed_terminal", 1), else_=0)), 0).label("failed_terminal"),
            func.coalesce(func.sum(sa_case((EventIngestJob.status == "conflict_rejected", 1), else_=0)), 0).label("conflict_rejected"),
        ).where(*filters)
    ).one()

    total = int(summary_row.total or 0)
    safe_page = max(1, page)
    safe_size = max(1, min(100, page_size))

    rows = db.scalars(
        select(EventIngestJob)
        .where(*filters)
        .order_by(desc(EventIngestJob.received_at_utc), EventIngestJob.id.asc())
        .offset((safe_page - 1) * safe_size)
        .limit(safe_size)
    ).all()

    return {
        "plant_id": plant_id,
        "summary": {
            "total": total,
            "queued": int(summary_row.queued or 0),
            "processing": int(summary_row.processing or 0),
            "retrying": int(summary_row.retrying or 0),
            "succeeded": int(summary_row.succeeded or 0),
            "failed_terminal": int(summary_row.failed_terminal or 0),
            "conflict_rejected": int(summary_row.conflict_rejected or 0),
        },
        "items": [serialize_ingest_job(r, tz) for r in rows],
        "pagination": {
            "page": safe_page,
            "page_size": safe_size,
            "total": total,
            "total_pages": max(1, math.ceil(total / safe_size)) if total > 0 else 1,
        },
        "is_synthetic": plant.is_synthetic,
    }
