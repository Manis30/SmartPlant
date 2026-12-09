from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import ActorContext, resolve_actor
from app.core.time_utils import to_plant_local_iso
from app.db.session import get_db
from app.models import (
    Alarm,
    AppRolePermission,
    AppUser,
    AuditEvent,
    DataQualityEvent,
    EnergyBaselineMv,
    IncidentCase,
    Notification,
    Plant,
    ProductionLine,
    ProductionOrder,
    SimulationRun,
    SourceEvent,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
    WorkAction,
    Zone,
)
from app.services.event_bus import live_bus
from app.services.serializers import serialize_case_summary

router = APIRouter()


@router.get("/health")
def health(db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    plant = db.get(Plant, "PL-01")
    sensor_count = db.scalar(select(func.count(TagMapping.id))) or 0
    return {
        "status": "ok",
        "database": "connected",
        "plant_id": plant.id if plant else None,
        "plant_timezone": plant.timezone if plant else settings.plant_timezone,
        "sensor_count": sensor_count,
        "domo_configured": settings.domo_configured,
        "domo_model": settings.domo_model,
        "advisory_only": True,
        "synthetic_demo": True,
    }


@router.get("/live/stream")
async def live_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream for synthetic live plant updates."""
    live_bus.register_loop(asyncio.get_running_loop())
    queue = live_bus.subscribe()

    async def event_generator():
        try:
            yield "event: connected\ndata: {\"status\":\"connected\",\"synthetic\":true}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            live_bus.unsubscribe(queue)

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
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = db.get(Plant, "PL-01")
    tz = plant.timezone if plant else "Asia/Kolkata"
    sim = db.get(SimulationRun, "SIM-CURRENT")
    sim_utc = sim.sim_time_utc if sim else None

    zones = db.scalars(select(Zone).where(Zone.plant_id == "PL-01")).all()
    lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").order_by(ProductionLine.id)).all()
    assets = db.scalars(select(UtilityAsset).where(UtilityAsset.plant_id == "PL-01").order_by(UtilityAsset.id)).all()
    orders = db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == "PL-01").order_by(ProductionOrder.line_id)).all()
    alarms = db.scalars(select(Alarm).where(Alarm.plant_id == "PL-01").order_by(desc(Alarm.raised_at_utc)).limit(25)).all()
    cases = db.scalars(
        select(IncidentCase)
        .where(IncidentCase.plant_id == "PL-01")
        .order_by(desc(IncidentCase.priority_score), desc(IncidentCase.opened_at_utc))
    ).all()
    quality_events = db.scalars(
        select(DataQualityEvent)
        .where(DataQualityEvent.plant_id == "PL-01")
        .order_by(desc(DataQualityEvent.detected_at_utc))
        .limit(20)
    ).all()
    notifications = db.scalars(
        select(Notification).where(Notification.plant_id == "PL-01").order_by(desc(Notification.created_at_utc)).limit(20)
    ).all()
    dedupe_count = db.scalar(
        select(func.count(SourceEvent.id)).where(SourceEvent.dedupe_status == "suppressed_duplicate")
    ) or 0
    mv_all = db.scalars(select(EnergyBaselineMv)).all()
    verified_kwh = sum(m.measured_savings_kwh or 0.0 for m in mv_all if m.status == "Verified")
    verified_inr = sum(m.measured_savings_inr or 0.0 for m in mv_all if m.status == "Verified")
    pending_kwh = sum(m.est_kwh for m in mv_all if m.status == "Pending")

    # Latest readings for key sensors (compressors, panels, boilers)
    key_tags = db.scalars(
        select(TagMapping)
        .where(TagMapping.plant_id == "PL-01", TagMapping.rule_code.is_not(None))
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
    stopped_lines = [l for l in lines if l.status == "stopped"]
    total_output_loss = sum(
        round(l.rated_uph * (1.0 - l.output_factor), 1) for l in lines if l.output_factor < 1.0
    )

    roles = db.scalars(select(AppRolePermission).where(AppRolePermission.plant_id == "PL-01")).all()
    users = db.scalars(select(AppUser).where(AppUser.plant_id == "PL-01")).all()
    audit_recent = db.scalars(
        select(AuditEvent).where(AuditEvent.plant_id == "PL-01").order_by(desc(AuditEvent.id)).limit(25)
    ).all()

    return {
        "plant": {
            "id": plant.id,
            "name": plant.name,
            "short_name": plant.short_name,
            "manufacturing_type": plant.manufacturing_type,
            "timezone": tz,
            "config_version": plant.config_version,
            "safety_boundary_note": plant.safety_boundary_note,
            "is_synthetic": True,
        },
        "actor": {"role": actor.role, "actor_name": actor.actor_name, "is_synthetic_role_switch": True},
        "simulation": {
            "scenario_key": sim.scenario_key if sim else "normal_operation",
            "status": sim.status if sim else "idle",
            "step_index": sim.step_index if sim else 0,
            "sim_time_utc": sim_utc.isoformat() if sim_utc else None,
            "sim_time_local": to_plant_local_iso(sim_utc, tz),
        },
        "kpis": {
            "open_cases": len(open_cases),
            "active_alarms": sum(1 for a in alarms if a.state == "Active"),
            "stopped_lines": len(stopped_lines),
            "output_loss_uph": round(total_output_loss, 1),
            "stale_or_bad_signals": stale_count + len(quality_events),
            "duplicates_suppressed": dedupe_count,
            "verified_savings_kwh": round(verified_kwh, 1),
            "verified_savings_inr": round(verified_inr, 0),
            "pending_estimated_kwh": round(pending_kwh, 1),
        },
        "zones": [{"id": z.id, "name": z.name, "kind": z.kind, "gx": z.gx, "gy": z.gy, "line_id": z.line_id} for z in zones],
        "lines": [
            {
                "id": l.id,
                "short_code": l.short_code,
                "name": l.name,
                "zone_id": l.zone_id,
                "status": l.status,
                "output_factor": l.output_factor,
                "rated_uph": l.rated_uph,
                "units_per_hour_actual": l.units_per_hour_actual,
                "current_kw": l.current_kw,
                "uses_compressed_air": l.uses_compressed_air,
                "status_reason": l.status_reason,
            }
            for l in lines
        ],
        "assets": [
            {"id": a.id, "name": a.name, "zone_id": a.zone_id, "asset_type": a.asset_type, "state": a.state, "owner_role": a.owner_role}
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
                "revenue_per_hour_inr": o.revenue_per_hour_inr,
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
        "cases": [serialize_case_summary(c, tz) for c in cases],
        "notifications": [
            {
                "id": n.id,
                "case_id": n.case_id,
                "target_roles": n.target_roles,
                "severity": n.severity,
                "subject": n.subject,
                "body": n.body,
                "channel": n.channel,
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
