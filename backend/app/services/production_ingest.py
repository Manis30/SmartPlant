from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import IncidentCase, LineStateTransition, Plant, ProductionLine, ProductionOrder, SourceEvent
from app.schemas.api import ProductionContextEventRequest
from app.services.agent_observability import record_agent_run
from app.services.config_service import MissingPlantConfiguration, get_num_config, get_threshold_map
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    _check_idempotency_and_record_source,
    log_audit,
    run_recovery_verification,
)


def ingest_production_context_event(
    db: Session,
    *,
    plant_id: str,
    body: ProductionContextEventRequest,
    actor: ActorContext,
    synthetic_replay: bool = False,
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise ValueError(f"Plant '{plant_id}' does not exist.")
    line = db.scalar(
        select(ProductionLine).where(ProductionLine.id == body.line_id, ProductionLine.plant_id == plant_id).with_for_update()
    )
    if not line:
        raise ValueError(f"Line '{body.line_id}' does not belong to plant '{plant_id}'.")
    if not plant.is_synthetic and line.is_synthetic:
        raise ValueError(f"Line '{body.line_id}' is synthetic and cannot accept live MES events.")

    if synthetic_replay and not (plant.is_synthetic and line.is_synthetic and body.source_id == "synthetic_replay"):
        raise ValueError("Replay observations require a synthetic plant and line.")

    order = None
    if body.order_code:
        order = db.scalar(
            select(ProductionOrder).where(
                ProductionOrder.plant_id == plant_id,
                ProductionOrder.line_id == line.id,
                ProductionOrder.order_code == body.order_code,
            )
        )
        if not order:
            raise ValueError(f"Order '{body.order_code}' is not configured for line '{line.id}'.")
        if not plant.is_synthetic and order.is_synthetic:
            raise ValueError(f"Order '{body.order_code}' is synthetic and cannot accept live MES events.")

    occurred_at = ensure_utc(body.source_ts_utc or utcnow())
    received_now = utcnow()
    tmap = get_threshold_map(db, plant_id)
    future_skew = get_num_config(tmap, "ingest_max_future_skew_s", 30.0)
    max_backfill = get_num_config(tmap, "ingest_max_backfill_s", 86400.0)
    if not synthetic_replay and occurred_at > received_now + timedelta(seconds=future_skew):
        raise ValueError("source_ts_utc is too far in the future for a production event.")
    if not synthetic_replay and occurred_at < received_now - timedelta(seconds=max_backfill):
        raise ValueError("Production events older than 24 hours must be backfilled through a controlled data import.")
    source_id = body.source_id
    payload = {
        "source_id": source_id,
        "source_sequence": body.source_sequence,
        "schema_version": body.schema_version,
        "source_ts_utc": occurred_at.isoformat(),
        "is_synthetic": bool(plant.is_synthetic),
        "line_id": line.id,
        "status": body.status,
        "units_per_hour_actual": body.units_per_hour_actual,
        "output_factor": body.output_factor,
        "status_reason": body.status_reason,
        "order_code": body.order_code,
        "completed_qty": body.completed_qty,
        "order_urgency_tier": body.order_urgency_tier,
        "good_units_total": body.good_units_total,
        "scrap_units_total": body.scrap_units_total,
        "planned_stop": body.planned_stop,
        "stop_reason_code": body.stop_reason_code,
    }
    source_event, duplicate = _check_idempotency_and_record_source(
        db,
        plant_id=plant_id,
        idempotency_key=body.idempotency_key,
        source_domain="production",
        event_type="MES_PRODUCTION_CONTEXT",
        asset_id=None,
        line_id=line.id,
        zone_id=None,
        employee_id=None,
        now_utc=occurred_at,
        config_version=plant.config_version if plant else 1,
        payload=payload,
    )
    if duplicate is not None:
        return duplicate
    if source_event is None:
        db.commit()
        return {"status": "suppressed_duplicate"}

    db.add(
        LineStateTransition(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            line_id=line.id,
            source_event_id=source_event.id,
            observed_at_utc=occurred_at,
            status=body.status,
            units_per_hour_actual=body.units_per_hour_actual,
            good_units_total=body.good_units_total,
            scrap_units_total=body.scrap_units_total,
            planned_stop=body.planned_stop,
            stop_reason_code=body.stop_reason_code,
            quality_status=source_event.quality_status or "good",
            is_synthetic=bool(plant.is_synthetic),
        )
    )

    current_source_ts = ensure_utc(line.source_updated_at_utc) if line.source_updated_at_utc else None
    if current_source_ts and occurred_at < current_source_ts:
        reason = f"Source timestamp {occurred_at.isoformat()} is older than applied line state {current_source_ts.isoformat()}."
        source_event.dedupe_status = "stale_rejected"
        source_event.quality_status = "rejected"
        source_event.payload = {**payload, "rejection_reason": reason}
        log_audit(
            db,
            plant_id=plant_id,
            actor_role="MES Ingestion",
            actor_name=source_id,
            kind="production_event_rejected",
            message=f"Rejected stale production context for line '{line.id}'.",
            at_utc=utcnow(),
            details={"source_event_id": source_event.id, "source_ts_utc": occurred_at.isoformat()},
        )
        db.commit()
        return {"status": "stale_rejected", "source_event_id": source_event.id, "reason": reason}

    if any(item is not None for item in (body.status, body.output_factor, body.units_per_hour_actual, body.status_reason)):
        line.state_source = source_id
        line.state_observed_at_utc = occurred_at
    if body.status is not None:
        line.status = body.status
    if body.units_per_hour_actual is not None:
        line.units_per_hour_actual = body.units_per_hour_actual
    if body.output_factor is not None:
        line.output_factor = body.output_factor
    if body.status_reason is not None:
        line.status_reason = body.status_reason
    line.source_updated_at_utc = occurred_at
    line.is_synthetic = bool(payload["is_synthetic"])
    if order:
        if body.completed_qty is not None:
            order.completed_qty = body.completed_qty
        if body.order_urgency_tier is not None:
            order.urgency_tier = body.order_urgency_tier
        order.is_synthetic = bool(payload["is_synthetic"])
    source_event.payload = payload
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="ProductionContextAgent",
        trigger_kind="mes_production_event",
        started_at_utc=utcnow(),
        ended_at_utc=utcnow(),
        status="succeeded",
        source_event_id=source_event.id,
        decision_mode="deterministic",
        model_used=False,
        summary=f"Applied timestamped MES state for line {line.id} ({line.status}, {line.units_per_hour_actual:.1f} units/hour).",
    )
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="production_context_updated",
        message=f"Applied MES production context for line '{line.id}'.",
        at_utc=utcnow(),
        details={"source_event_id": source_event.id, "line_id": line.id, "source_id": source_id},
    )
    live_bus.emit_durable(
        db,
        event_type="production_context_updated",
        data={
            "plant_id": plant_id,
            "line_id": line.id,
            "status": line.status,
            "units_per_hour_actual": line.units_per_hour_actual,
            "source_event_id": source_event.id,
        },
        plant_id=plant_id,
        source_event_id=source_event.id,
    )
    db.commit()

    verified_cases: list[dict[str, str]] = []
    checked_status = line.status == "running" if plant.is_synthetic else body.status is not None
    if not synthetic_replay and checked_status:
        cases = db.scalars(
            select(IncidentCase)
            .where(
                IncidentCase.plant_id == plant_id,
                IncidentCase.status != "Closed",
                *([] if plant.is_synthetic else [IncidentCase.status.in_(["Pending Verification", "Verifying", "Verification Failed"])]),
                IncidentCase.affected_lines.contains([line.id]),
            )
            .order_by(desc(IncidentCase.opened_at_utc)).limit(25)
        ).all()
        for case in cases:
            try:
                result = run_recovery_verification(
                    db,
                    case_id=case.id,
                    now_utc=occurred_at,
                    actor=ActorContext(
                        role="MES Connector",
                        actor_name=source_id,
                        plant_id=plant_id,
                        is_synthetic_role_switch=False,
                        auth_mode="integration",
                        allowed_plant_ids=(plant_id,),
                    ),
                    plant_id=plant_id,
                    source_event_id=source_event.id,
                )
            except MissingPlantConfiguration as exc:
                db.rollback()
                result = {"status": "configuration_required", "missing_key": exc.key}
            verified_cases.append({"case_id": case.id, "status": str(result.get("status", "checked")),
                                   **({"missing_key": result["missing_key"]} if "missing_key" in result else {})})

    return {
        "status": "accepted",
        "source_event_id": source_event.id,
        "line_id": line.id,
        "line_status": line.status,
        "verified_cases": verified_cases,
        "is_synthetic": bool(payload["is_synthetic"]),
    }
