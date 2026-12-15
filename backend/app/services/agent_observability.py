from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import case as sa_case, desc, func, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import SessionLocal, set_plant_scope
from app.models import AgentExecutionRun, AuditEvent, CaseEvent, IncidentCase, Plant, SourceEvent

ALLOWED_RUN_STATUSES = {"succeeded", "partial", "failed"}
ALLOWED_DIGITAL_TOOLS = {
    "open_or_correlate_case",
    "notify_owner",
    "record_evidence",
    "create_pending_mv_record",
    "schedule_recheck",
    "tag_data_quality",
}
ALLOWED_DECISION_MODES = {
    "deterministic",
    "hybrid_deterministic_plus_model",
    "model_advisory_with_fallback",
}


def sanitize_failure_category(raw: str | Exception | None) -> str | None:
    """Normalize failures into bounded sanitized categories without tokens, tracebacks, or PII."""
    if raw is None:
        return None
    if isinstance(raw, Exception):
        msg = str(raw).lower()
        if "not found" in msg:
            return "entity_not_found"
        if "future" in msg:
            return "future_timestamp"
        if "correction" in msg or "reconciliation" in msg:
            return "unconfigured_correction_policy"
        if "approval" in msg or "policy" in msg:
            return "policy_rejected"
        if isinstance(raw, ValueError):
            return "validation_error"
        return f"exception_{type(raw).__name__.lower()}"[:64]

    cleaned = "".join(ch if (ch.isalnum() or ch in {"_", "-"}) else "_" for ch in str(raw).strip().lower())
    return cleaned[:64] or "unknown_failure"


def _sanitize_summary(text: str, max_len: int = 360) -> str:
    # Strip any accidental secret/PII/CoT markers defensively
    lowered = text.lower()
    for forbidden in ("developer-token", "ddci", "bearer ", "chain-of-thought"):
        if forbidden in lowered:
            return "Agent run summary redacted for secret/policy safety."
    return text.strip()[:max_len]


def record_agent_run(
    db: Session,
    *,
    plant_id: str,
    agent_name: str,
    trigger_kind: str,
    started_at_utc: datetime,
    ended_at_utc: datetime | None = None,
    status: str = "succeeded",
    run_id: str | None = None,
    parent_run_id: str | None = None,
    source_event_id: str | None = None,
    case_id: str | None = None,
    decision_mode: str = "deterministic",
    model_used: bool = False,
    model_provider: str | None = None,
    model_id: str | None = None,
    model_version: str | None = None,
    evidence_ids: list[str] | None = None,
    recommendation_ids: list[str] | None = None,
    permitted_tools_used: list[str] | None = None,
    failure_category: str | Exception | None = None,
    retry_count: int = 0,
    retry_or_fallback_outcome: str | None = None,
    summary: str = "",
) -> AgentExecutionRun:
    """
    Persist a durable AgentExecutionRun record in PostgreSQL.
    Never marks an incomplete or failed run as 'succeeded', and strips any non-allow-listed tools.
    """
    safe_end = ensure_utc(ended_at_utc) if ended_at_utc is not None else ensure_utc(utcnow())
    safe_cat = sanitize_failure_category(failure_category)

    # Guard invariant: an incomplete run or non-benign failure cannot be recorded as succeeded
    resolved_status = status if status in ALLOWED_RUN_STATUSES else "failed"
    if ended_at_utc is None and resolved_status == "succeeded":
        resolved_status = "partial"
    if safe_cat is not None and resolved_status == "succeeded" and safe_cat != "domo_not_configured":
        resolved_status = "partial"

    resolved_mode = decision_mode if decision_mode in ALLOWED_DECISION_MODES else "deterministic"
    safe_tools = sorted({t for t in (permitted_tools_used or []) if t in ALLOWED_DIGITAL_TOOLS})
    safe_ev = list(dict.fromkeys(str(e) for e in (evidence_ids or []) if e))
    safe_rec = list(dict.fromkeys(str(r) for r in (recommendation_ids or []) if r))
    plant = db.get(Plant, plant_id)
    origin_is_synthetic = bool(plant.is_synthetic) if plant else True
    source_event = db.get(SourceEvent, source_event_id) if source_event_id else None
    case = db.get(IncidentCase, case_id) if case_id else None
    if source_event is not None:
        origin_is_synthetic = source_event.is_synthetic
    elif case is not None:
        origin_is_synthetic = case.is_synthetic

    row = AgentExecutionRun(
        id=run_id or str(uuid.uuid4()),
        plant_id=plant_id,
        agent_name=agent_name[:64],
        parent_run_id=parent_run_id,
        source_event_id=source_event_id,
        case_id=case_id,
        trigger_kind=trigger_kind[:48],
        started_at_utc=ensure_utc(started_at_utc),
        ended_at_utc=safe_end,
        status=resolved_status,
        decision_mode=resolved_mode,
        model_used=bool(model_used),
        model_provider=model_provider[:48] if model_provider else None,
        model_id=model_id[:120] if model_id else None,
        model_version=model_version[:64] if model_version else None,
        evidence_ids=safe_ev,
        recommendation_ids=safe_rec,
        permitted_tools_used=safe_tools,
        failure_category=safe_cat,
        retry_count=max(0, int(retry_count)),
        retry_or_fallback_outcome=retry_or_fallback_outcome[:96] if retry_or_fallback_outcome else None,
        summary=_sanitize_summary(summary),
        is_synthetic=origin_is_synthetic,
    )
    db.add(row)
    db.flush()
    return row


def record_failed_agent_run_isolated(
    *,
    plant_id: str,
    agent_name: str,
    trigger_kind: str,
    started_at_utc: datetime,
    run_id: str | None = None,
    parent_run_id: str | None = None,
    source_event_id: str | None = None,
    case_id: str | None = None,
    exc: Exception,
    summary: str = "",
) -> None:
    """Persist a failed agent execution trace in an independent transaction so rolled-back errors stay durable."""
    try:
        with SessionLocal() as err_db:
            set_plant_scope(err_db, plant_id)
            if not err_db.get(Plant, plant_id):
                return
            valid_case = case_id if (case_id and err_db.get(IncidentCase, case_id)) else None
            valid_source_event = source_event_id if (source_event_id and err_db.get(SourceEvent, source_event_id)) else None
            safe_run_id = None if (run_id and err_db.get(AgentExecutionRun, run_id)) else run_id
            record_agent_run(
                err_db,
                plant_id=plant_id,
                agent_name=agent_name,
                trigger_kind=trigger_kind,
                started_at_utc=started_at_utc,
                ended_at_utc=utcnow(),
                status="failed",
                run_id=safe_run_id,
                parent_run_id=parent_run_id,
                source_event_id=valid_source_event,
                case_id=valid_case,
                decision_mode="deterministic",
                model_used=False,
                failure_category=exc,
                retry_or_fallback_outcome="aborted_without_mutation",
                summary=summary or f"{agent_name} execution failed ({sanitize_failure_category(exc)}).",
            )
            err_db.commit()
    except Exception:
        # Observability failure must never mask the primary domain error
        pass


def serialize_agent_run(run: AgentExecutionRun, tz: str) -> dict[str, Any]:
    return {
        "run_id": run.id,
        "plant_id": run.plant_id,
        "agent_name": run.agent_name,
        "parent_run_id": run.parent_run_id,
        "source_event_id": run.source_event_id,
        "case_id": run.case_id,
        "trigger_kind": run.trigger_kind,
        "started_at_utc": run.started_at_utc.isoformat(),
        "ended_at_utc": run.ended_at_utc.isoformat() if run.ended_at_utc else None,
        "started_at_local": to_plant_local_iso(run.started_at_utc, tz),
        "ended_at_local": to_plant_local_iso(run.ended_at_utc, tz),
        "status": run.status,
        "decision_mode": run.decision_mode,
        "model_used": run.model_used,
        "model_provider": run.model_provider,
        "model_id": run.model_id,
        "model_version": run.model_version,
        "evidence_ids": run.evidence_ids or [],
        "recommendation_ids": run.recommendation_ids or [],
        "permitted_tools_used": run.permitted_tools_used or [],
        "failure_category": run.failure_category,
        "retry_count": run.retry_count,
        "retry_or_fallback_outcome": run.retry_or_fallback_outcome,
        "investigation_report": run.investigation_report,
        "summary": run.summary,
        "is_synthetic": run.is_synthetic,
    }


def get_agent_execution_trace(
    db: Session,
    *,
    plant_id: str,
    case_id: str | None = None,
    source_event_id: str | None = None,
    agent_name: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    """Read-only, plant-scoped paginated agent execution trace reusing linked CaseEvent & AuditEvent counts."""
    plant = db.get(Plant, plant_id)
    if not plant:
        raise ValueError(f"Plant '{plant_id}' not found")
    tz = plant.timezone

    resolved_case: IncidentCase | None = None
    if case_id:
        resolved_case = db.get(IncidentCase, case_id)
        if not resolved_case:
            resolved_case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.case_code == case_id)
            )
        if not resolved_case or resolved_case.plant_id != plant_id:
            raise ValueError(f"Case '{case_id}' not found in plant '{plant_id}'")

    resolved_event: SourceEvent | None = None
    if source_event_id:
        resolved_event = db.get(SourceEvent, source_event_id)
        if not resolved_event or resolved_event.plant_id != plant_id:
            raise ValueError(f"SourceEvent '{source_event_id}' not found in plant '{plant_id}'")

    filters = [AgentExecutionRun.plant_id == plant_id]
    if resolved_case:
        filters.append(AgentExecutionRun.case_id == resolved_case.id)
    if resolved_event:
        filters.append(AgentExecutionRun.source_event_id == resolved_event.id)
    if agent_name:
        filters.append(AgentExecutionRun.agent_name == agent_name)
    if status:
        filters.append(AgentExecutionRun.status == status)

    counts_row = db.execute(
        select(
            func.count(AgentExecutionRun.id).label("total"),
            func.coalesce(func.sum(sa_case((AgentExecutionRun.status == "succeeded", 1), else_=0)), 0).label("succeeded"),
            func.coalesce(func.sum(sa_case((AgentExecutionRun.status == "partial", 1), else_=0)), 0).label("partial"),
            func.coalesce(func.sum(sa_case((AgentExecutionRun.status == "failed", 1), else_=0)), 0).label("failed"),
            func.coalesce(func.sum(sa_case((AgentExecutionRun.model_used.is_(True), 1), else_=0)), 0).label("model_runs"),
        ).where(*filters)
    ).one()

    total = int(counts_row.total or 0)
    safe_page = max(1, page)
    safe_size = max(1, min(100, page_size))

    rows = db.scalars(
        select(AgentExecutionRun)
        .where(*filters)
        .order_by(desc(AgentExecutionRun.started_at_utc), AgentExecutionRun.id.asc())
        .offset((safe_page - 1) * safe_size)
        .limit(safe_size)
    ).all()

    linked_case_events = (
        int(db.scalar(select(func.count(CaseEvent.id)).where(CaseEvent.case_id == resolved_case.id)) or 0)
        if resolved_case
        else None
    )
    linked_audit_events = (
        int(
            db.scalar(
                select(func.count(AuditEvent.id)).where(
                    AuditEvent.plant_id == plant_id,
                    AuditEvent.case_id == resolved_case.id,
                )
            )
            or 0
        )
        if resolved_case
        else None
    )

    return {
        "plant_id": plant_id,
        "case_id": resolved_case.id if resolved_case else None,
        "case_code": resolved_case.case_code if resolved_case else None,
        "source_event_id": resolved_event.id if resolved_event else None,
        "summary": {
            "total": total,
            "succeeded": int(counts_row.succeeded or 0),
            "partial": int(counts_row.partial or 0),
            "failed": int(counts_row.failed or 0),
            "model_assisted_runs": int(counts_row.model_runs or 0),
            "linked_case_events": linked_case_events,
            "linked_audit_events": linked_audit_events,
        },
        "items": [serialize_agent_run(r, tz) for r in rows],
        "pagination": {
            "page": safe_page,
            "page_size": safe_size,
            "total": total,
            "total_pages": max(1, math.ceil(total / safe_size)) if total > 0 else 1,
            "order_by": "started_at_utc DESC, id ASC",
        },
        "is_synthetic": plant.is_synthetic,
    }
