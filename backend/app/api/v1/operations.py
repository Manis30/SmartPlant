from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, func, select, text
from sqlalchemy.orm import Session

from app.adapters.contracts import ADAPTER_CATALOG
from app.core.config import get_settings
from app.core.security import ActorContext, canonical_role, resolve_actor, resolve_plant_id
from app.core.time_utils import to_plant_local_iso, utcnow
from app.db.session import SessionLocal, get_db, set_plant_scope
from app.models import (
    Alarm,
    AppRolePermission,
    AppUser,
    AuditEvent,
    DataQualityEvent,
    EnergyBaselineMv,
    IncidentCase,
    Notification,
    NotificationDelivery,
    Plant,
    ProductionLine,
    ProductionOrder,
    SimulationRun,
    SourceEvent,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
    Zone,
)
from app.services.event_bus import (
    build_resync_payload,
    fetch_outbox_events,
    format_resync_sse_frame,
    format_sse_frame,
    get_outbox_cursor_bounds,
    is_cursor_expired,
    live_bus,
    serialize_outbox_item,
)
from app.services.plant_clock import plant_now_utc
from app.services.audit_chain import GENESIS_HASH, calculate_event_hash
from app.services.event_ingest_queue import get_worker_health_summary
from app.services.data_readiness import assess_plant_data_readiness
from app.services.recovery_coordinator import compute_plant_value_summary
from app.services.serializers import serialize_case_summary

router = APIRouter()


@router.get("/metrics", response_class=PlainTextResponse)
def metrics(
    metrics_token: str | None = Header(default=None, alias="X-Metrics-Token"),
    db: Session = Depends(get_db),
) -> str:
    settings = get_settings()
    if not settings.metrics_enabled or not settings.metrics_token:
        raise HTTPException(status_code=404, detail="Metrics endpoint is disabled.")
    if metrics_token != settings.metrics_token:
        raise HTTPException(status_code=401, detail="Invalid metrics token.")
    worker = get_worker_health_summary(db)
    queue = worker.get("queue", {})
    lines = [
        f"smartplant_ingest_jobs_total {queue.get('total_jobs', 0)}",
        f"smartplant_ingest_jobs_pending {queue.get('pending_jobs', 0)}",
        f"smartplant_ingest_dead_letters {queue.get('dead_letters', 0)}",
        f"smartplant_ingest_expired_leases {queue.get('expired_leases', 0)}",
        f"smartplant_workers_active {worker.get('active_workers', 0)}",
    ]
    return "\n".join(lines) + "\n"


@router.get("/data-readiness")
def data_readiness(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Report domain evidence freshness and configuration gaps for the selected plant."""
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    return assess_plant_data_readiness(db, plant=plant, now_utc=utcnow())


@router.get("/audit/integrity")
def verify_audit_integrity(
    plant_id: str = Depends(resolve_plant_id),
    offset: int = Query(default=0, ge=0, le=10_000_000),
    limit: int = Query(default=500, ge=1, le=2_000),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Verify a bounded audit-chain page; full history is never loaded into memory."""
    if canonical_role(actor.role) != "Plant Manager":
        raise HTTPException(status_code=403, detail="Plant Manager role required to verify audit integrity")
    total_events = db.scalar(
        select(func.count(AuditEvent.id)).where(AuditEvent.plant_id == plant_id)
    ) or 0
    predecessor = None
    if offset:
        predecessor = db.scalar(
            select(AuditEvent)
            .where(AuditEvent.plant_id == plant_id)
            .order_by(AuditEvent.id)
            .offset(offset - 1)
            .limit(1)
        )
    events = db.scalars(
        select(AuditEvent)
        .where(AuditEvent.plant_id == plant_id)
        .order_by(AuditEvent.id)
        .offset(offset)
        .limit(limit)
    ).all()
    expected_previous = predecessor.event_hash if predecessor else GENESIS_HASH
    first_invalid_event_id = None
    checked = 0
    for event in events:
        if event.previous_hash != expected_previous or not event.event_hash:
            first_invalid_event_id = event.id
            break
        if calculate_event_hash(event) != event.event_hash:
            first_invalid_event_id = event.id
            break
        expected_previous = event.event_hash
        checked += 1
    return {
        "plant_id": plant_id,
        "valid": first_invalid_event_id is None,
        "offset": offset,
        "limit": limit,
        "checked_events": checked,
        "total_events": total_events,
        "has_more": offset + len(events) < total_events,
        "first_invalid_event_id": first_invalid_event_id,
        "latest_verified_hash": expected_previous if checked else None,
    }


@router.get("/health")
def health(
    plant_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    settings = get_settings()
    requested_pid = (plant_id or "PL-01").strip()[:32]
    plant = db.get(Plant, requested_pid) or db.get(Plant, "PL-01")
    set_plant_scope(db, plant.id if plant else requested_pid)
    sensor_count = db.scalar(select(func.count(TagMapping.id)).where(TagMapping.plant_id == (plant.id if plant else requested_pid))) or 0
    worker_summary = get_worker_health_summary(db)
    return {
        "status": "ok",
        "database": "connected",
        "plant_id": plant.id if plant else None,
        "plant_timezone": plant.timezone if plant else settings.plant_timezone,
        "currency_code": plant.currency_code if plant else "INR",
        "currency_symbol": plant.currency_symbol if plant else "₹",
        "sensor_count": sensor_count,
        "auth_mode": settings.auth_mode,
        "demo_auth_enabled": settings.demo_auth_enabled,
        "domo_configured": settings.domo_configured,
        "domo_model": settings.domo_model,
        "process_role": settings.process_role,
        "in_process_worker_enabled": settings.in_process_worker_enabled,
        "live_ticker_enabled": settings.live_ticker_enabled,
        "active_ingest_workers": worker_summary["active_workers"],
        "advisory_only": True,
        "synthetic_demo": True,
    }


@router.get("/ready")
def ready(db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    try:
        db.execute(text("SELECT 1"))
        if settings.app_env == "production":
            identity = db.execute(text("SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).mappings().one_or_none()
            if not identity or identity["current_user"] not in {"smartplant_api", "smartplant_worker"} or identity["rolsuper"] or identity["rolbypassrls"]:
                raise HTTPException(status_code=503, detail="Production database identity is not an isolated runtime role.")
        # The health probe has no tenant identity. Check schema access here.
        db.execute(select(Plant.id).limit(0))
        worker_summary = get_worker_health_summary(db)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Readiness check failed ({type(exc).__name__}): database or seed unavailable.",
        ) from exc
    return {
        "status": "ready",
        "database": "ready",
        "seeded_plants": None,
        "domo_configured": settings.domo_configured,
        "process_role": settings.process_role,
        "in_process_worker_enabled": settings.in_process_worker_enabled,
        "live_ticker_enabled": settings.live_ticker_enabled,
        "active_ingest_workers": worker_summary["active_workers"],
        "advisory_only": True,
        "synthetic_demo": True,
    }


@router.get("/events/workers")
def list_ingest_workers(
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Read-only sanitized health/heartbeat view of active and recent PostgreSQL EventIngestJob workers."""
    settings = get_settings()
    summary = get_worker_health_summary(db)
    return {
        "process_role": settings.process_role,
        "in_process_worker_enabled": settings.in_process_worker_enabled,
        "live_ticker_enabled": settings.live_ticker_enabled,
        **summary,
    }


@router.get("/plants")
def list_plants(
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    # OIDC identities may only discover plants they are entitled to access.
    # Demo mode retains the plant picker, but exposes only synthetic fixtures.
    query = select(Plant).order_by(Plant.id)
    if actor.auth_mode == "oidc":
        if not actor.allowed_plant_ids:
            return []
        query = query.where(Plant.id.in_(actor.allowed_plant_ids))
    else:
        query = query.where(Plant.is_synthetic.is_(True))
        query = query.execution_options(allow_global_code_scan=True)
    plants = db.scalars(query).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "short_name": p.short_name,
            "manufacturing_type": p.manufacturing_type,
            "timezone": p.timezone,
            "currency_code": p.currency_code,
            "currency_symbol": p.currency_symbol,
            "unit_system": p.unit_system,
            "config_version": p.config_version,
            "is_synthetic": p.is_synthetic,
            "operating_mode": p.operating_mode,
            "production_source_mode": p.production_source_mode,
        }
        for p in plants
    ]


@router.get("/adapters/contracts")
def get_adapter_contracts(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    return {
        "advisory_only": True,
        "plant_id": plant_id,
        "plant_is_synthetic": plant.is_synthetic,
        "operating_mode": plant.operating_mode,
        "production_source_mode": plant.production_source_mode,
        "synthetic_development_default": True,
        "synthetic_adapters_active": plant.is_synthetic,
        "customer_integration_note": (
            "Synthetic adapters remain the development default. Optional read-only OPC UA, authenticated MES events, "
            "human EHS reports, workforce event intake, and explicitly requested generic CMMS submission are implemented; "
            "vendor-specific mappings, HRMS snapshots, and customer OIDC provisioning still require site configuration."
        ),
        "adapters": ADAPTER_CATALOG,
    }


@router.get("/operations/value-summary")
def get_operations_value_summary(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return compute_plant_value_summary(db, plant_id=plant_id)


def _fetch_live_batch_sync(
    plant_id: str,
    after_id: int,
    limit: int = 100,
) -> tuple[list[tuple[int, str]], dict[str, Any] | None]:
    with SessionLocal() as stream_db:
        set_plant_scope(stream_db, plant_id)
        plant = stream_db.get(Plant, plant_id)
        bounds = get_outbox_cursor_bounds(stream_db, plant_id=plant_id)
        if is_cursor_expired(bounds, requested_cursor=after_id):
            return [], build_resync_payload(
                plant_id=plant_id,
                requested_cursor=after_id,
                bounds=bounds,
                is_synthetic=plant.is_synthetic if plant else True,
            )
        rows = fetch_outbox_events(stream_db, plant_id=plant_id, after_id=after_id, limit=limit)
        return [(r.id, format_sse_frame(r)) for r in rows], None


@router.get("/live/events")
def list_live_events(
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    x_plant_id: str | None = Header(default=None, alias="X-Plant-Id"),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Read-only, plant-scoped paginated recovery endpoint backed by LiveStreamOutbox."""
    if x_plant_id and x_plant_id.strip() != plant_id:
        raise HTTPException(status_code=403, detail="Header X-Plant-Id conflicts with requested plant_id.")
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    bounds = get_outbox_cursor_bounds(db, plant_id=plant_id)
    if is_cursor_expired(bounds, requested_cursor=after_id):
        resync = build_resync_payload(
            plant_id=plant_id,
            requested_cursor=after_id,
            bounds=bounds,
            is_synthetic=plant.is_synthetic,
        )
        return {
            **resync,
            "after_id": after_id,
            "next_after_id": bounds["latest_available_cursor"],
            "latest_cursor": bounds["latest_available_cursor"],
            "has_more": False,
            "items": [],
        }

    rows = fetch_outbox_events(db, plant_id=plant_id, after_id=after_id, limit=limit + 1)
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [serialize_outbox_item(r, plant.timezone) for r in page_rows]
    next_after = page_rows[-1].id if page_rows else after_id
    return {
        "status": "ok",
        "resync_required": False,
        "plant_id": plant_id,
        "after_id": after_id,
        "next_after_id": next_after,
        "earliest_available_cursor": bounds["earliest_available_cursor"],
        "latest_available_cursor": bounds["latest_available_cursor"],
        "latest_cursor": bounds["latest_available_cursor"],
        "pruned_through_cursor": bounds["pruned_through_cursor"],
        "retained_count": bounds["retained_count"],
        "has_more": has_more,
        "items": items,
        "is_synthetic": plant.is_synthetic,
    }


@router.get("/live/stream")
async def live_stream(
    request: Request,
    last_event_id: int | None = Query(default=None, ge=0),
    plant_id: str = Depends(resolve_plant_id),
    x_plant_id: str | None = Header(default=None, alias="X-Plant-Id"),
    _actor: ActorContext = Depends(resolve_actor),
) -> StreamingResponse:
    """
    Cross-process Server-Sent Events stream backed by PostgreSQL LiveStreamOutbox + LISTEN/NOTIFY.
    Supports Last-Event-ID / last_event_id cursor replay, explicit `resync_required` on expired
    cursors, plant scoping, role validation, and keepalives.
    """
    if x_plant_id and x_plant_id.strip() != plant_id:
        raise HTTPException(status_code=403, detail="Header X-Plant-Id conflicts with requested plant_id.")

    header_cursor_raw = request.headers.get("last-event-id")
    parsed_cursor: int | None = last_event_id
    if parsed_cursor is None and header_cursor_raw is not None and header_cursor_raw.strip() != "":
        try:
            parsed_cursor = int(header_cursor_raw.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Last-Event-ID cursor.") from exc
        if parsed_cursor < 0:
            raise HTTPException(status_code=400, detail="Last-Event-ID cursor must be non-negative.")

    def _init_stream_sync() -> tuple[bool, int, dict[str, Any] | None, dict[str, Any]]:
        with SessionLocal() as init_db:
            set_plant_scope(init_db, plant_id)
            plant = init_db.get(Plant, plant_id)
            if not plant:
                return False, 0, None, {}
            bounds = get_outbox_cursor_bounds(init_db, plant_id=plant_id)
            if parsed_cursor is not None and is_cursor_expired(bounds, requested_cursor=parsed_cursor):
                return (
                    True,
                    parsed_cursor,
                    build_resync_payload(
                        plant_id=plant_id,
                        requested_cursor=parsed_cursor,
                        bounds=bounds,
                        is_synthetic=plant.is_synthetic,
                    ),
                    bounds,
                )
            cur = parsed_cursor if parsed_cursor is not None else bounds["latest_available_cursor"]
            return True, cur, None, bounds

    plant_exists, start_cursor, initial_resync, initial_bounds = await asyncio.to_thread(_init_stream_sync)
    if not plant_exists:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")

    live_bus.register_loop(asyncio.get_running_loop())
    try:
        sub = live_bus.subscribe(plant_id=plant_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    async def event_generator():
        cursor = start_cursor
        try:
            if initial_resync is not None:
                yield format_resync_sse_frame(initial_resync)
                return

            connect_payload = json.dumps(
                {
                    "status": "connected",
                    "plant_id": plant_id,
                    "cursor": cursor,
                    "earliest_available_cursor": initial_bounds.get("earliest_available_cursor"),
                    "latest_available_cursor": initial_bounds.get("latest_available_cursor"),
                    "pruned_through_cursor": initial_bounds.get("pruned_through_cursor"),
                    "synthetic": True,
                }
            )
            yield f"retry: 3000\nevent: connected\ndata: {connect_payload}\n\n"
            while True:
                if await request.is_disconnected():
                    break

                # Drain any pending durable outbox rows in bounded batches
                while True:
                    batch, resync_payload = await asyncio.to_thread(_fetch_live_batch_sync, plant_id, cursor, 100)
                    if resync_payload is not None:
                        yield format_resync_sse_frame(resync_payload)
                        return
                    if not batch:
                        break
                    for row_id, frame in batch:
                        if await request.is_disconnected():
                            return
                        yield frame
                        cursor = row_id
                    if len(batch) < 100:
                        break

                sub.event.clear()
                # Re-check once after clearing event so an intervening NOTIFY is never missed
                recheck, resync_recheck = await asyncio.to_thread(_fetch_live_batch_sync, plant_id, cursor, 100)
                if resync_recheck is not None:
                    yield format_resync_sse_frame(resync_recheck)
                    return
                if recheck:
                    for row_id, frame in recheck:
                        if await request.is_disconnected():
                            return
                        yield frame
                        cursor = row_id
                    continue

                try:
                    await asyncio.wait_for(sub.event.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            live_bus.unsubscribe(sub)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/operations/board")
def operations_board(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    tz = plant.timezone
    sim = db.get(SimulationRun, f"SIM-{plant_id}") if plant.is_synthetic else None
    sim_utc = plant_now_utc(db, plant_id)

    zones = db.scalars(select(Zone).where(Zone.plant_id == plant_id)).all()
    lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id).order_by(ProductionLine.id)).all()
    assets = db.scalars(select(UtilityAsset).where(UtilityAsset.plant_id == plant_id).order_by(UtilityAsset.id)).all()
    orders = db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == plant_id).order_by(ProductionOrder.line_id)).all()
    alarms = db.scalars(select(Alarm).where(Alarm.plant_id == plant_id).order_by(desc(Alarm.raised_at_utc)).limit(25)).all()
    cases = db.scalars(
        select(IncidentCase)
        .where(IncidentCase.plant_id == plant_id)
        .order_by(desc(IncidentCase.priority_score), desc(IncidentCase.opened_at_utc))
    ).all()
    quality_events = db.scalars(
        select(DataQualityEvent)
        .where(DataQualityEvent.plant_id == plant_id)
        .order_by(desc(DataQualityEvent.detected_at_utc))
        .limit(20)
    ).all()
    notifications = db.scalars(
        select(Notification).where(Notification.plant_id == plant_id).order_by(desc(Notification.created_at_utc)).limit(20)
    ).all()
    delivery_by_notification = {
        row.notification_id: row
        for row in db.scalars(
            select(NotificationDelivery).where(
                NotificationDelivery.plant_id == plant_id,
                NotificationDelivery.notification_id.in_([item.id for item in notifications] or ["__none__"]),
            )
        ).all()
    }
    dedupe_count = db.scalar(
        select(func.count(SourceEvent.id)).where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.dedupe_status == "suppressed_duplicate",
        )
    ) or 0
    source_sequence_rejections = db.scalar(
        select(func.count(SourceEvent.id)).where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.dedupe_status.in_(["sequence_conflict", "stale_sequence"]),
        )
    ) or 0
    mv_all = db.scalars(
        select(EnergyBaselineMv)
        .join(IncidentCase, EnergyBaselineMv.case_id == IncidentCase.id)
        .where(IncidentCase.plant_id == plant_id)
    ).all()
    verified_kwh = sum(m.measured_savings_kwh or 0.0 for m in mv_all if m.status == "Verified")
    verified_value = sum(m.measured_savings or 0.0 for m in mv_all if m.status == "Verified")
    pending_kwh = [m.est_kwh for m in mv_all if m.status == "Pending" and m.est_kwh is not None]

    # Latest readings for key sensors
    key_tags = db.scalars(
        select(TagMapping)
        .where(TagMapping.plant_id == plant_id, TagMapping.rule_code.is_not(None))
        .order_by(TagMapping.id)
    ).all()
    latest_signals = []
    stale_count = 0
    for tag in key_tags[:24]:
        r = db.scalar(
            select(TelemetryReading)
            .where(TelemetryReading.sensor_id == tag.id)
            .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
            .limit(1)
        )
        q_flag = r.quality_flag if r else "missing"
        if q_flag != "good":
            stale_count += 1
        latest_signals.append(
            {
                "sensor_id": tag.id,
                "asset_id": tag.asset_id,
                "metric_key": tag.metric_key,
                "value": round(float(r.value), 2) if r and r.value is not None else None,
                "unit": tag.unit,
                "lo_limit": tag.lo_limit,
                "hi_limit": tag.hi_limit,
                "rule_code": tag.rule_code,
                "quality_flag": q_flag,
                "ts_local": to_plant_local_iso(r.ts_utc, tz) if r else None,
            }
        )

    open_cases = [c for c in cases if c.status != "Closed"]
    stopped_lines = [line for line in lines if line.status == "stopped"]
    total_output_loss = sum(
        round(line.rated_uph * (1.0 - line.output_factor), 1) for line in lines if line.output_factor < 1.0
    )

    roles = db.scalars(select(AppRolePermission).where(AppRolePermission.plant_id == plant_id)).all()
    users = db.scalars(select(AppUser).where(AppUser.plant_id == plant_id)).all()
    audit_recent = db.scalars(
        select(AuditEvent).where(AuditEvent.plant_id == plant_id).order_by(desc(AuditEvent.id)).limit(25)
    ).all()
    value_summary = compute_plant_value_summary(db, plant_id=plant_id)

    return {
        "plant": {
            "id": plant.id,
            "name": plant.name,
            "short_name": plant.short_name,
            "manufacturing_type": plant.manufacturing_type,
            "timezone": tz,
            "currency_code": plant.currency_code,
            "currency_symbol": plant.currency_symbol,
            "unit_system": plant.unit_system,
            "config_version": plant.config_version,
            "safety_boundary_note": plant.safety_boundary_note,
            "is_synthetic": plant.is_synthetic,
        },
        "actor": {"role": actor.role, "actor_name": actor.actor_name, "is_synthetic_role_switch": actor.is_synthetic_role_switch},
        "simulation": {
            "scenario_key": sim.scenario_key if sim else ("normal_operation" if plant.is_synthetic else "live_data"),
            "status": sim.status if sim else ("idle" if plant.is_synthetic else "live"),
            "step_index": sim.step_index if sim else 0,
            "live_stream_active": sim.live_stream_active if sim else False,
            "tick_interval_s": sim.tick_interval_s if sim else 5,
            "sim_time_utc": sim_utc.isoformat() if sim_utc else None,
            "sim_time_local": to_plant_local_iso(sim_utc, tz),
            "clock_mode": "synthetic_replay" if plant.is_synthetic else "wall_clock",
        },
        "value_summary": value_summary,
        "kpis": {
            "open_cases": len(open_cases),
            "active_alarms": sum(1 for a in alarms if a.state == "Active"),
            "stopped_lines": len(stopped_lines),
            "output_loss_uph": round(total_output_loss, 1),
            "stale_or_bad_signals": stale_count + len(quality_events),
            "duplicates_suppressed": dedupe_count,
            "source_sequence_rejections": source_sequence_rejections,
            "verified_savings_kwh": round(verified_kwh, 1),
            "verified_savings": round(verified_value, 0),
            "pending_estimated_kwh": round(sum(pending_kwh), 1) if pending_kwh else None,
        },
        "zones": [{"id": z.id, "name": z.name, "kind": z.kind, "gx": z.gx, "gy": z.gy, "line_id": z.line_id} for z in zones],
        "lines": [
            {
                "id": line.id,
                "short_code": line.short_code,
                "name": line.name,
                "zone_id": line.zone_id,
                "status": line.status,
                "output_factor": line.output_factor,
                "rated_uph": line.rated_uph,
                "units_per_hour_actual": line.units_per_hour_actual,
                "current_kw": line.current_kw,
                "uses_compressed_air": line.uses_compressed_air,
                "status_reason": line.status_reason,
            }
            for line in lines
        ],
        "assets": [
            {"id": a.id, "name": a.name, "zone_id": a.zone_id, "asset_type": a.asset_type, "state": a.state, "owner_role": canonical_role(a.owner_role) or a.owner_role}
            for a in assets
        ],
        "orders": [
            {
                "id": o.id,
                "order_code": o.order_code,
                "line_id": o.line_id,
                "customer_name": o.customer_name,
                "product_name": o.product_name,
                "urgency_tier": o.urgency_tier,
                "revenue_per_hour": o.revenue_per_hour,
                "contribution_margin_per_hour": o.contribution_margin_per_hour,
                "margin_basis_reference": o.margin_basis_reference,
                "due_local": to_plant_local_iso(o.due_utc, tz),
            }
            for o in orders
        ],
        "signals": latest_signals,
        "quality_events": [
            {
                "id": q.id,
                "sensor_id": q.sensor_id,
                "asset_id": q.asset_id,
                "quality_flag": q.quality_flag,
                "details": q.details,
                "blocks_recovery_claim": q.blocks_recovery_claim,
                "detected_at_local": to_plant_local_iso(q.detected_at_utc, tz),
            }
            for q in quality_events
        ],
        "alarms": [
            {
                "id": a.id,
                "sensor_id": a.sensor_id,
                "asset_id": a.asset_id,
                "rule_code": a.rule_code,
                "rule_name": a.rule_name,
                "severity": a.severity,
                "is_critical": a.is_critical,
                "value": a.value,
                "threshold_expr": a.threshold_expr,
                "state": a.state,
                "ack_by": a.ack_by,
                "ack_breached": a.ack_breached,
                "case_id": a.case_id,
                "raised_at_local": to_plant_local_iso(a.raised_at_utc, tz),
            }
            for a in alarms
        ],
        "cases": [serialize_case_summary(c, tz, plant.currency_code, plant.currency_symbol) for c in cases],
        "notifications": [
            {
                "id": n.id,
                "case_id": n.case_id,
                "target_roles": n.target_roles,
                "severity": n.severity,
                "subject": n.subject,
                "body": n.body,
                "channel": n.channel,
                "delivery_status": delivery_by_notification[n.id].status if n.id in delivery_by_notification else "in_app_only",
                "delivery_error_category": delivery_by_notification[n.id].error_category if n.id in delivery_by_notification else None,
                "delivered_at_local": to_plant_local_iso(delivery_by_notification[n.id].delivered_at_utc, tz) if n.id in delivery_by_notification else None,
                "read": n.read,
                "created_at_local": to_plant_local_iso(n.created_at_utc, tz),
            }
            for n in notifications
        ],
        "roles": [{"role": r.role, "ui_group": r.ui_group, "approval_level": r.approval_level, "can_approve": r.can_approve, "can_execute_actions": r.can_execute_actions, "can_edit_config": r.can_edit_config} for r in roles],
        "users": [{"id": u.id, "role": u.role, "name": u.name} for u in users],
        "audit_recent": [
            {
                "id": a.id,
                "case_id": a.case_id,
                "actor_role": a.actor_role,
                "kind": a.kind,
                "message": a.message,
                "created_at_local": to_plant_local_iso(a.created_at_utc, tz),
            }
            for a in audit_recent
        ],
    }
