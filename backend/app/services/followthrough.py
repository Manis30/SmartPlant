from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta

from sqlalchemy import desc, or_, select, text

from app.core.security import ActorContext
from app.core.time_utils import utcnow
from app.db.session import SessionLocal
from app.models import ActionCommitment, DataQualityEvent, EhsPanelHeartbeat, EventIngestJob, IncidentCase, Plant, ScheduledJob, TagMapping, TelemetryReading, WorkAction
from app.services.agent_observability import record_agent_run
from app.services.data_readiness import EHS_PANEL_HEARTBEAT_MAX_AGE_SECONDS
from app.services.recovery_coordinator import _emit_owner_notification_once, append_case_event, check_and_escalate_slas, run_recovery_verification

logger = logging.getLogger("smartplant.followthrough")
_FOLLOWTHROUGH_LOCK_NAMESPACE = 88421002


def run_due_scheduled_jobs(*, plant_id: str, now_utc: datetime) -> int:
    """Lease due case rechecks, execute them, and supersede obsolete investigation steps when evidence recovers."""
    leased: list[str] = []
    with SessionLocal() as db:
        rows = db.scalars(
            select(ScheduledJob)
            .where(
                ScheduledJob.plant_id == plant_id,
                or_(
                    (ScheduledJob.status == "queued") & (ScheduledJob.run_at_utc <= now_utc),
                    (ScheduledJob.status == "processing") & (ScheduledJob.locked_until_utc <= now_utc),
                ),
            )
            .order_by(ScheduledJob.run_at_utc, ScheduledJob.id)
            .with_for_update(skip_locked=True)
            .limit(50)
        ).all()
        for job in rows:
            job.status = "processing"
            job.attempts += 1
            job.locked_until_utc = now_utc + timedelta(seconds=90)
            leased.append(job.id)
        db.commit()

    for job_id in leased:
        try:
            with SessionLocal() as db:
                job = db.get(ScheduledJob, job_id)
                if not job or job.status != "processing":
                    continue
                case = db.get(IncidentCase, job.case_id)
                action = db.get(WorkAction, job.work_action_id) if job.work_action_id else None
                if not case or case.status == "Closed" or (job.job_type != "recovery_window_check" and (not action or action.status in {"Completed", "Failed", "Superseded"})):
                    job.status = "cancelled"
                    job.completed_at_utc = now_utc
                    job.locked_until_utc = None
                    db.commit()
                    continue

                result = run_recovery_verification(
                    db,
                    case_id=case.id,
                    now_utc=now_utc,
                    actor=ActorContext(
                        role="Follow-through Engine",
                        actor_name="Scheduled Recovery Check",
                        plant_id=plant_id,
                        is_synthetic_role_switch=False,
                        auth_mode="integration",
                        allowed_plant_ids=(plant_id,),
                    ),
                    plant_id=plant_id,
                )
                if job.job_type == "recovery_window_check":
                    job.status = "completed"
                    job.completed_at_utc = now_utc
                    job.locked_until_utc = None
                    db.commit()
                    continue
                if result.get("equipment_recovered") and result.get("production_recovered"):
                    commitment = db.scalar(select(ActionCommitment).where(ActionCommitment.work_action_id == action.id))
                    action.status = "Superseded"
                    action.notes = list(action.notes or []) + [
                        {
                            "ts_utc": now_utc.isoformat(),
                            "role": "Follow-through Engine",
                            "text": "Automatically superseded because scheduled verification confirmed equipment and production recovery.",
                        }
                    ]
                    if commitment and commitment.status not in {"Completed", "Cancelled"}:
                        commitment.status = "Cancelled"
                        commitment.updated_at_utc = now_utc
                    append_case_event(
                        db,
                        case,
                        event_kind="scheduled_action_superseded",
                        to_status=None,
                        actor_role="Follow-through Engine",
                        actor_name="Scheduled Recovery Check",
                        summary=f"Obsolete investigation action {action.action_code} was superseded after verified line recovery.",
                        details={"scheduled_job_id": job.id, "verification_status": result.get("status")},
                        at_utc=now_utc,
                    )
                    run_recovery_verification(
                        db,
                        case_id=case.id,
                        now_utc=now_utc,
                        actor=ActorContext(
                            role="Follow-through Engine",
                            actor_name="Scheduled Recovery Check",
                            plant_id=plant_id,
                            is_synthetic_role_switch=False,
                            auth_mode="integration",
                            allowed_plant_ids=(plant_id,),
                        ),
                        plant_id=plant_id,
                    )
                job.status = "completed"
                job.completed_at_utc = now_utc
                job.locked_until_utc = None
                job.last_error_category = None
                record_agent_run(
                    db,
                    plant_id=plant_id,
                    agent_name="ScheduledFollowThroughAgent",
                    trigger_kind="scheduled_recovery_recheck",
                    started_at_utc=now_utc,
                    ended_at_utc=utcnow(),
                    status="succeeded",
                    case_id=case.id,
                    decision_mode="deterministic",
                    model_used=False,
                    summary=f"Executed due recovery recheck job {job.id} for {case.case_code}.",
                )
                db.commit()
        except Exception as exc:
            with SessionLocal() as db:
                job = db.get(ScheduledJob, job_id)
                if not job:
                    continue
                job.last_error_category = type(exc).__name__.lower()[:64]
                job.locked_until_utc = None
                if job.attempts >= job.max_attempts:
                    job.status = "failed_terminal"
                    job.completed_at_utc = now_utc
                    _emit_owner_notification_once(
                        db,
                        plant_id=plant_id,
                        case_id=job.case_id,
                        target_roles=["Plant Manager", "Production Line Supervisor"],
                        severity="critical",
                        subject=f"SCHEDULED CHECK FAILED: {job.id}",
                        body="The automated recovery recheck reached terminal failure. Review the case and run verification manually.",
                        now_utc=now_utc,
                    )
                else:
                    job.status = "queued"
                    job.run_at_utc = now_utc + timedelta(seconds=min(900, 30 * (2 ** job.attempts)))
                db.commit()
            logger.warning("Scheduled follow-through job failed (job_id=%s, error_type=%s)", job_id, type(exc).__name__)
    return len(leased)


def assess_source_health(db, *, plant_id: str, now_utc: datetime) -> int:
    """Track silent and flat-lined sources and resolve alerts after recovery."""
    changed = 0
    tags = db.scalars(select(TagMapping).where(TagMapping.plant_id == plant_id)).all()
    for tag in tags:
        readings = db.scalars(
            select(TelemetryReading)
            .where(TelemetryReading.plant_id == plant_id, TelemetryReading.sensor_id == tag.id)
            .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
            .limit(5)
        ).all()
        latest = readings[0] if readings else None
        stale = latest is None or (now_utc - latest.ts_utc).total_seconds() > tag.stale_after_s
        flatlined = (
            len(readings) >= 5
            and all(row.quality_flag == "good" and row.value is not None for row in readings)
            and len({row.value for row in readings}) == 1
            and len({row.ts_utc for row in readings}) == 5
        )
        issue = "silent" if stale else "flatline" if flatlined else None
        active = db.scalars(
            select(DataQualityEvent).where(
                DataQualityEvent.plant_id == plant_id,
                DataQualityEvent.sensor_id == tag.id,
                DataQualityEvent.resolved_at_utc.is_(None),
                DataQualityEvent.quality_flag.in_(["silent", "flatline"]),
            )
        ).all()
        if issue:
            matching = next((event for event in active if event.quality_flag == issue), None)
            if matching is None:
                db.add(
                    DataQualityEvent(
                        plant_id=plant_id,
                        sensor_id=tag.id,
                        asset_id=tag.asset_id,
                        quality_flag=issue,
                        details=(
                            f"Source {tag.source_protocol} tag {tag.id} has no recent sample."
                            if issue == "silent"
                            else f"Source {tag.source_protocol} tag {tag.id} has five identical consecutive good samples."
                        ),
                        blocks_recovery_claim=True,
                        detected_at_utc=now_utc,
                    )
                )
                changed += 1
        for event in active:
            if issue is None or event.quality_flag != issue:
                event.resolved_at_utc = now_utc
                changed += 1
    return changed


def alert_on_panel_connectivity(db, *, plant_id: str, now_utc: datetime) -> int:
    cutoff = now_utc - timedelta(seconds=EHS_PANEL_HEARTBEAT_MAX_AGE_SECONDS)
    panels = db.scalars(select(EhsPanelHeartbeat).join(Plant, Plant.id == EhsPanelHeartbeat.plant_id).where(
        EhsPanelHeartbeat.plant_id == plant_id,
        Plant.is_synthetic.is_(False),
        EhsPanelHeartbeat.connectivity_alerted_at_utc.is_(None),
        or_(EhsPanelHeartbeat.last_seen_at_utc < cutoff, EhsPanelHeartbeat.reported_state == "communication_fault"),
    ).order_by(EhsPanelHeartbeat.last_seen_at_utc, EhsPanelHeartbeat.id)
        .limit(100).with_for_update(of=EhsPanelHeartbeat, skip_locked=True)).all()
    for panel in panels:
        reason = "reported a communication fault" if panel.reported_state == "communication_fault" else "missed its heartbeat window"
        _emit_owner_notification_once(
            db, plant_id=plant_id, case_id=None, target_roles=["Production Line Supervisor", "Plant Manager"],
            severity="critical", subject=f"EHS panel connectivity: {panel.panel_id} ({panel.last_seen_at_utc.isoformat()})",
            body=f"Read-only EHS panel {panel.panel_id} {reason}. Confirm site status through approved safety procedures.",
            now_utc=now_utc,
        )
        panel.connectivity_alerted_at_utc = now_utc
    return len(panels)


def run_followthrough_sweep(now_utc: datetime | None = None) -> int:
    """Run one cluster-safe SLA sweep for each plant using wall-clock time."""
    sweep_time = now_utc or utcnow()
    completed = 0
    with SessionLocal() as db:
        plant_ids = db.scalars(select(Plant.id).order_by(Plant.id)).all()
        for plant_id in plant_ids:
            lock_id = int.from_bytes(hashlib.sha256(plant_id.encode()).digest()[:4], "big") & 0x7FFFFFFF
            acquired = db.scalar(
                text("SELECT pg_try_advisory_xact_lock(:namespace, :plant_key)"),
                {"namespace": _FOLLOWTHROUGH_LOCK_NAMESPACE, "plant_key": lock_id},
            )
            if not acquired:
                db.rollback()
                continue
            trust_changes = (
                assess_source_health(db, plant_id=plant_id, now_utc=sweep_time)
                + alert_on_panel_connectivity(db, plant_id=plant_id, now_utc=sweep_time)
            )
            if trust_changes:
                record_agent_run(
                    db,
                    plant_id=plant_id,
                    agent_name="DataTrustAgent",
                    trigger_kind="scheduled_source_health_check",
                    started_at_utc=sweep_time,
                    ended_at_utc=sweep_time,
                    status="succeeded",
                    decision_mode="deterministic",
                    summary=f"Data trust scan recorded or resolved {trust_changes} source-health finding(s).",
                )
            run_due_scheduled_jobs(plant_id=plant_id, now_utc=sweep_time)
            due_commitments = db.scalars(
                select(ActionCommitment)
                .join(IncidentCase, ActionCommitment.case_id == IncidentCase.id)
                .where(
                    IncidentCase.plant_id == plant_id,
                    ActionCommitment.status.in_(["Requested", "Committed", "Overdue"]),
                    ActionCommitment.due_utc.is_not(None),
                    ActionCommitment.due_utc <= sweep_time,
                )
            ).all()
            for commitment in due_commitments:
                if commitment.status != "Overdue":
                    commitment.status = "Overdue"
                chase_due = (
                    commitment.last_chased_at_utc is None
                    or commitment.last_chased_at_utc <= sweep_time - timedelta(minutes=15)
                )
                if not chase_due:
                    continue
                action = db.get(WorkAction, commitment.work_action_id)
                case = db.get(IncidentCase, commitment.case_id)
                if not action or not case or action.status in {"Completed", "Failed", "Superseded"}:
                    commitment.status = "Cancelled" if action and action.status != "Completed" else "Completed"
                    continue
                commitment.chase_count += 1
                commitment.last_chased_at_utc = sweep_time
                commitment.updated_at_utc = sweep_time
                _emit_owner_notification_once(
                    db,
                    plant_id=plant_id,
                    case_id=case.id,
                    target_roles=[commitment.owner_role, "Plant Manager"],
                    severity="critical" if commitment.chase_count > 1 else "warn",
                    subject=f"FOLLOW-UP {commitment.chase_count}: {action.action_code} is overdue",
                    body=(
                        f"{commitment.owner_name}, commitment for {action.title} is overdue. "
                        f"Due {commitment.due_utc.isoformat()}. Update the commitment or record completion evidence."
                    ),
                    now_utc=sweep_time,
                )
            dead_letters = db.scalars(
                select(EventIngestJob)
                .where(
                    EventIngestJob.plant_id == plant_id,
                    EventIngestJob.status == "failed_terminal",
                    EventIngestJob.dead_letter_alerted_at_utc.is_(None),
                )
                .order_by(EventIngestJob.received_at_utc, EventIngestJob.id)
                .limit(100)
            ).all()
            for job in dead_letters:
                _emit_owner_notification_once(
                    db,
                    plant_id=plant_id,
                    case_id=None,
                    target_roles=["Plant Manager", "Plant Manager"],
                    severity="critical",
                    subject=f"DEAD LETTER: {job.source_domain} ingest {job.id}",
                    body=(
                        f"An event from {job.source_domain} reached terminal failure after {job.attempts} attempt(s). "
                        f"Source event type: {job.event_type}. Review the event ingest job and source health."
                    ),
                    now_utc=sweep_time,
                )
                job.dead_letter_alerted_at_utc = sweep_time
                record_agent_run(
                    db,
                    plant_id=plant_id,
                    agent_name="IngestReliabilityAgent",
                    trigger_kind="dead_letter_alert",
                    started_at_utc=sweep_time,
                    ended_at_utc=sweep_time,
                    status="succeeded",
                    source_event_id=job.source_event_id,
                    case_id=job.case_id,
                    decision_mode="deterministic",
                    model_used=False,
                    summary=f"Alerted plant owners that {job.source_domain} ingest job {job.id} reached terminal failure.",
                )
            check_and_escalate_slas(
                db,
                sweep_time,
                plant_id=plant_id,
                trigger_kind="scheduled_followthrough_sweep",
                emit_when_idle=False,
            )
            db.commit()
            completed += 1
    return completed
