"""Advisory load-shift evaluation from plant rates and an explicit operator scenario."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import timedelta
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor, resolve_plant_id
from app.core.time_utils import ensure_utc, utcnow
from app.db.session import get_db
from app.models import IncidentCase, MeterBoundary, ProductionOrder, TariffSchedule
from app.optimization.load_shift import SLOT_MINUTES, FlexibleLoad, LoadShiftProblem, LoadShiftResult, solve_load_shift
from app.services.config_service import get_plant, get_threshold_map, valid_numeric_config
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import log_audit

router = APIRouter()
_SLOT = timedelta(minutes=SLOT_MINUTES)


class LoadShiftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1, max_length=36)
    meter_boundary_id: str = Field(min_length=1, max_length=48)
    starts_at_utc: AwareDatetime
    baseline_watts: list[Annotated[int, Field(strict=True, ge=0, le=30_000_000)]] = Field(min_length=1, max_length=96)
    prior_billed_peak_watts: int = Field(strict=True, ge=0, le=30_000_000)
    loads: list[FlexibleLoad] = Field(min_length=1, max_length=24)


class LoadShiftResponse(BaseModel):
    plant_id: str
    case_id: str
    meter_boundary_id: str
    starts_at_utc: AwareDatetime
    tariff_ids_by_slot: list[str]
    production_order_ids: list[str]
    currency_code: str
    config_version: int
    input_hash: str
    audit_event_id: int
    is_synthetic: bool
    value_stage: Literal["estimated", "unavailable"]
    approval_required_before_operational_change: Literal[True] = True
    input_basis: Literal["operator_scenario_and_plant_tariff"] = "operator_scenario_and_plant_tariff"
    result: LoadShiftResult


def _scaled(value: float, *, label: str) -> int:
    if not math.isfinite(value):
        raise HTTPException(422, detail=f"{label} must be finite.")
    scaled = Decimal(str(value)) * 1000
    if scaled != scaled.to_integral_value() or abs(scaled) > 30_000_000:
        raise HTTPException(422, detail=f"{label} exceeds supported bounds or precision.")
    return int(scaled)


def _in_tariff(row: TariffSchedule, hour: int) -> bool:
    if not 0 <= row.from_hour < 24 or not 0 <= row.to_hour <= 24 or row.from_hour == row.to_hour:
        return False
    if row.from_hour < row.to_hour:
        return row.from_hour <= hour < row.to_hour
    return hour >= row.from_hour or hour < row.to_hour


@router.post("/optimization/load-shift", response_model=LoadShiftResponse)
def evaluate_load_shift(
    body: LoadShiftRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> LoadShiftResponse:
    if actor.role not in {"Plant Manager", "Production Line Supervisor"}:
        raise HTTPException(403, detail="Plant Manager or Production Line Supervisor required.")
    plant = get_plant(db, plant_id)
    case = db.scalar(select(IncidentCase).where(
        IncidentCase.id == body.case_id, IncidentCase.plant_id == plant_id,
        IncidentCase.is_synthetic.is_(plant.is_synthetic),
    ))
    meter = db.scalar(select(MeterBoundary).where(
        MeterBoundary.id == body.meter_boundary_id, MeterBoundary.plant_id == plant_id,
        MeterBoundary.boundary_type == "main_feeder",
    ))
    if not case or not meter:
        raise HTTPException(404, detail="A case and main-feeder boundary in the selected plant are required.")
    if case.status == "Closed":
        raise HTTPException(409, detail="Load-shift evaluation requires an open case.")
    now = utcnow()
    start = ensure_utc(body.starts_at_utc)
    if start < now or start > now + timedelta(days=7):
        raise HTTPException(422, detail="The scenario must start within the next seven days.")
    if start.minute % SLOT_MINUTES or start.second or start.microsecond:
        raise HTTPException(422, detail="The horizon must start on a UTC 15-minute boundary.")
    config = get_threshold_map(db, plant_id)
    configured = {}
    for key in ("optimization_demand_limit_kw", "optimization_demand_rate_per_kw"):
        row = config.get(key)
        value = row.value_num if row else None
        if value is None or not valid_numeric_config(key, value):
            raise HTTPException(422, detail=f"Plant configuration required for {key}.")
        configured[key] = _scaled(value, label=key)
    if not plant.currency_code:
        raise HTTPException(422, detail="Plant currency must be configured.")
    zone = ZoneInfo(plant.timezone)
    tariffs = list(db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant_id).limit(101)))
    if len(tariffs) > 100:
        raise HTTPException(422, detail="Tariff schedule exceeds the supported row count.")
    tariff_ids: list[str] = []
    rates: list[int] = []
    for slot in range(len(body.baseline_watts)):
        instant = start + slot * _SLOT
        first = instant.astimezone(zone).hour
        last = (instant + _SLOT - timedelta(microseconds=1)).astimezone(zone).hour
        active_start = [t for t in tariffs if _in_tariff(t, first)]
        active_end = [t for t in tariffs if _in_tariff(t, last)]
        if len(active_start) != 1 or active_start != active_end:
            raise HTTPException(422, detail=f"Slot {slot} requires exactly one tariff for its full duration.")
        tariff_row = active_start[0]
        tariff_ids.append(str(tariff_row.id))
        rates.append(_scaled(tariff_row.rate_per_kwh, label="tariff_rate_per_kwh"))

    order_ids = sorted({load.production_order_id for load in body.loads if load.production_order_id})
    orders = {order.id: order for order in db.scalars(select(ProductionOrder).where(
        ProductionOrder.id.in_(order_ids), ProductionOrder.plant_id == plant_id,
        ProductionOrder.is_synthetic.is_(plant.is_synthetic),
    ))} if order_ids else {}
    if set(orders) != set(order_ids):
        raise HTTPException(404, detail="A referenced production order is outside plant scope or unavailable.")
    loads = []
    for load in body.loads:
        order = orders.get(load.production_order_id) if load.production_order_id else None
        if order and order.line_id not in (case.affected_lines or []):
            raise HTTPException(422, detail="A referenced production order is outside the case's affected lines.")
        if order:
            due_slot = min(load.due_slot, (ensure_utc(order.due_utc) - start) // _SLOT)
            if due_slot < 1:
                raise HTTPException(422, detail="A referenced order is due before the first slot can finish.")
            load = load.model_copy(update={"due_slot": due_slot})
        loads.append(load)
    try:
        problem = LoadShiftProblem(
            loads=loads, baseline_watts=body.baseline_watts, tariff_milli_per_kwh=rates,
            demand_cap_watts=configured["optimization_demand_limit_kw"],
            demand_charge_milli_per_kw=configured["optimization_demand_rate_per_kw"],
            prior_billed_peak_watts=body.prior_billed_peak_watts,
        )
    except ValidationError as exc:
        raise HTTPException(422, detail="Load scenario exceeds model bounds or contains duplicate load IDs.") from exc
    result = solve_load_shift(problem)
    provenance = {
        "plant_id": plant_id, "case_id": case.id, "meter_boundary_id": meter.id,
        "starts_at_utc": start.isoformat(), "tariff_ids_by_slot": tariff_ids,
        "plant_config_version": plant.config_version, "currency_code": plant.currency_code,
        "problem": problem.model_dump(mode="json"), "method": "cp_sat_load_shift_v1",
    }
    input_hash = hashlib.sha256(json.dumps(provenance, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    audit = log_audit(
        db, plant_id=plant_id, case_id=case.id, actor_role=actor.role, actor_name=actor.actor_name,
        actor_issuer=actor.issuer, actor_subject=actor.subject, kind="load_shift_scenario_evaluated",
        message="Evaluated an advisory load-shift scenario.",
        details={"input_hash": input_hash, "inputs": provenance, "result": result.model_dump(mode="json")},
        at_utc=now,
    )
    live_bus.emit_durable(
        db, event_type="optimization_evaluated", plant_id=plant_id, case_id=case.id, audit_event_id=audit.id,
        data={"plant_id": plant_id, "case_id": case.id, "status": result.status, "input_hash": input_hash},
    )
    db.commit()
    return LoadShiftResponse(
        plant_id=plant_id, case_id=case.id, meter_boundary_id=meter.id, starts_at_utc=start,
        tariff_ids_by_slot=tariff_ids, production_order_ids=order_ids, currency_code=plant.currency_code,
        config_version=plant.config_version, input_hash=input_hash, audit_event_id=audit.id,
        is_synthetic=plant.is_synthetic, value_stage="estimated" if result.objective_numerator is not None else "unavailable",
        result=result,
    )
