from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import ProductionLine, ProductionOrder, SourceEvent
from app.services.config_service import get_plant
from app.services.data_readiness import LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS


@dataclass
class ProductionImpactSummary:
    stopped_lines: list[str]
    exposed_lines: list[str]
    total_output_loss_uph: float
    revenue_at_risk_per_hour: float
    contribution_margin_at_risk_per_hour: float | None
    highest_order_urgency: str
    max_urgency_weight: float
    impacted_orders: list[dict[str, Any]]
    estimated_downtime_min: int
    production_state_status: str
    unverified_line_ids: list[str]


def assess_production_context(
    db: Session,
    affected_line_ids: list[str],
    is_critical: bool,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> ProductionImpactSummary:
    """Evaluate stopped/exposed lines and order urgency from the selected plant's active provenance."""
    if not affected_line_ids:
        return ProductionImpactSummary(
            stopped_lines=[],
            exposed_lines=[],
            total_output_loss_uph=0.0,
            revenue_at_risk_per_hour=0.0,
            contribution_margin_at_risk_per_hour=None,
            highest_order_urgency="Standard",
            max_urgency_weight=1.0,
            impacted_orders=[],
            estimated_downtime_min=15,
            production_state_status="not_applicable",
            unverified_line_ids=[],
        )

    plant = get_plant(db, plant_id)
    origin_filter_lines = [] if plant.is_synthetic else [ProductionLine.is_synthetic.is_(False)]
    origin_filter_orders = [] if plant.is_synthetic else [ProductionOrder.is_synthetic.is_(False)]
    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            ProductionLine.id.in_(affected_line_ids),
            *origin_filter_lines,
        )
    ).all()
    orders = db.scalars(
        select(ProductionOrder).where(
            ProductionOrder.plant_id == plant_id,
            ProductionOrder.line_id.in_(affected_line_ids),
            *origin_filter_orders,
        )
    ).all()
    usable_line_ids: set[str] = set()
    unverified_line_ids: set[str] = set()
    if plant.is_synthetic:
        usable_line_ids = {line.id for line in lines}
    else:
        for line in lines:
            event = db.scalar(
                select(SourceEvent)
                .where(
                    SourceEvent.plant_id == plant_id,
                    SourceEvent.line_id == line.id,
                    SourceEvent.source_domain == "production",
                    SourceEvent.is_synthetic.is_(False),
                    SourceEvent.dedupe_status == "accepted",
                )
                .order_by(SourceEvent.occurred_at_utc.desc(), SourceEvent.received_at_utc.desc())
                .limit(1)
            )
            payload = event.payload if event else {}
            age = (ensure_utc(now_utc) - ensure_utc(event.occurred_at_utc)).total_seconds() if event else None
            complete = (
                isinstance(payload, dict)
                and payload.get("status") in {"running", "degraded", "stopped"}
                and payload.get("units_per_hour_actual") is not None
                and payload.get("output_factor") is not None
            )
            if complete and age is not None and -30 <= age <= LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS:
                usable_line_ids.add(line.id)
            else:
                unverified_line_ids.add(line.id)
        unverified_line_ids.update(set(affected_line_ids) - {line.id for line in lines})
    order_by_line = {o.line_id: o for o in orders}

    stopped: list[str] = []
    exposed: list[str] = []
    loss_uph = 0.0
    rev_hr = 0.0
    margin_hr = 0.0
    has_margin = False
    max_weight = 1.0
    highest_tier = "Standard"
    tier_rank = {"Standard": 1, "High": 2, "Critical": 3}
    impacted_orders: list[dict[str, Any]] = []

    for line in lines:
        if line.id not in usable_line_ids:
            continue
        if line.status == "stopped":
            stopped.append(line.id)
            factor_loss = 1.0
        else:
            exposed.append(line.id)
            factor_loss = max(0.0, 1.0 - line.output_factor)
        loss_uph += round(line.rated_uph * factor_loss, 1)

        ord_rec = order_by_line.get(line.id)
        if ord_rec:
            rev_hr += round(ord_rec.revenue_per_hour * factor_loss, 0)
            if ord_rec.contribution_margin_per_hour is not None and ord_rec.margin_basis_reference:
                margin_hr += ord_rec.contribution_margin_per_hour * factor_loss
                has_margin = True
            if ord_rec.urgency_weight > max_weight:
                max_weight = ord_rec.urgency_weight
            if tier_rank.get(ord_rec.urgency_tier, 1) > tier_rank.get(highest_tier, 1):
                highest_tier = ord_rec.urgency_tier
            hrs_to_due = max(0.0, (ensure_utc(ord_rec.due_utc) - ensure_utc(now_utc)).total_seconds() / 3600.0)
            impacted_orders.append(
                {
                    "order_id": ord_rec.id,
                    "order_code": ord_rec.order_code,
                    "line_id": line.id,
                    "customer": ord_rec.customer_name,
                    "product": ord_rec.product_name,
                    "remaining_qty": max(0, ord_rec.target_qty - ord_rec.completed_qty),
                    "urgency_tier": ord_rec.urgency_tier,
                    "urgency_weight": ord_rec.urgency_weight,
                    "hours_to_due": round(hrs_to_due, 1),
                    "revenue_at_risk_per_hour": round(ord_rec.revenue_per_hour * factor_loss, 0),
                    "contribution_margin_at_risk_per_hour": (
                        round(ord_rec.contribution_margin_per_hour * factor_loss, 2)
                        if ord_rec.contribution_margin_per_hour is not None and ord_rec.margin_basis_reference else None
                    ),
                }
            )

    return ProductionImpactSummary(
        stopped_lines=stopped,
        exposed_lines=exposed,
        total_output_loss_uph=round(loss_uph, 1),
        revenue_at_risk_per_hour=round(rev_hr, 0),
        contribution_margin_at_risk_per_hour=round(margin_hr, 2) if has_margin else None,
        highest_order_urgency=highest_tier,
        max_urgency_weight=max_weight,
        impacted_orders=impacted_orders,
        estimated_downtime_min=0 if not plant.is_synthetic and not usable_line_ids else 45 if stopped else 20,
        production_state_status=(
            "not_applicable" if plant.is_synthetic else
            "unverified" if not usable_line_ids else
            "partial" if unverified_line_ids else "ready"
        ),
        unverified_line_ids=sorted(unverified_line_ids),
    )


def verify_production_recovery(
    db: Session,
    affected_line_ids: list[str],
    plant_id: str = "PL-01",
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """
    Independently verify that affected production lines have resumed output.
    If equipment recovered while production remains stopped, returns next_investigation guidance.
    """
    if not affected_line_ids:
        return True, [{"name": "No production lines affected", "ok": True, "detail": "N/A"}], None

    plant = get_plant(db, plant_id)
    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            ProductionLine.id.in_(affected_line_ids),
            *([] if plant.is_synthetic else [ProductionLine.is_synthetic.is_(False)]),
        )
    ).all()

    checks: list[dict[str, Any]] = []
    found_ids = {line.id for line in lines}
    missing_ids = sorted(set(affected_line_ids) - found_ids)
    checks.extend(
        {"name": f"{line_id} live production context", "ok": False, "detail": "Live MES line mapping or measurements are not available."}
        for line_id in missing_ids
    )
    all_resumed = not missing_ids
    still_stopped: list[str] = []

    for line in lines:
        if not plant.is_synthetic:
            event = db.scalar(
                select(SourceEvent)
                .where(
                    SourceEvent.plant_id == plant_id,
                    SourceEvent.line_id == line.id,
                    SourceEvent.source_domain == "production",
                    SourceEvent.is_synthetic.is_(False),
                    SourceEvent.dedupe_status == "accepted",
                )
                .order_by(SourceEvent.occurred_at_utc.desc(), SourceEvent.received_at_utc.desc())
                .limit(1)
            )
            payload = event.payload if event else {}
            age = (ensure_utc(now_utc or utcnow()) - ensure_utc(event.occurred_at_utc)).total_seconds() if event else None
            complete = (
                isinstance(payload, dict)
                and payload.get("status") in {"running", "degraded", "stopped"}
                and payload.get("units_per_hour_actual") is not None
                and payload.get("output_factor") is not None
            )
            if not complete or age is None or age < -30 or age > LIVE_PRODUCTION_STATE_MAX_AGE_SECONDS:
                all_resumed = False
                still_stopped.append(f"{line.id} (live MES state missing, incomplete, or stale)")
                checks.append({"name": f"{line.id} current MES state", "ok": False, "detail": "No recent complete live MES snapshot; production recovery cannot be confirmed."})
                continue
        resumed = line.status == "running" and line.output_factor >= 0.85 and line.units_per_hour_actual >= line.rated_uph * 0.8
        if not resumed:
            all_resumed = False
            still_stopped.append(f"{line.id} ({line.status}, {line.units_per_hour_actual:.1f}/{line.rated_uph:.0f} {line.unit_name}/h)")
        checks.append(
            {
                "name": f"{line.id} output resumed",
                "ok": resumed,
                "detail": f"Status={line.status}, output={line.units_per_hour_actual:.1f}/{line.rated_uph:.0f} {line.unit_name}/h (factor {line.output_factor:.2f})"
                + (f" — {line.status_reason}" if line.status_reason else ""),
            }
        )

    next_inv = None
    if not all_resumed:
        next_inv = (
            f"Utilities pressure recovered, but production remains stopped/degraded on {', '.join(still_stopped)}. "
            "Route next investigation to line feeder panel, CNC/machine interlock reset, and operator readiness."
        )
    return all_resumed, checks, next_inv
