from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import ProductionLine, ProductionOrder


@dataclass
class ProductionImpactSummary:
    stopped_lines: list[str]
    exposed_lines: list[str]
    total_output_loss_uph: float
    revenue_at_risk_per_hr_inr: float
    highest_order_urgency: str
    max_urgency_weight: float
    impacted_orders: list[dict[str, Any]]
    estimated_downtime_min: int


def assess_production_context(
    db: Session,
    affected_line_ids: list[str],
    is_critical: bool,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> ProductionImpactSummary:
    """Evaluate stopped/exposed lines, hourly output loss, and synthetic order urgency."""
    if not affected_line_ids:
        return ProductionImpactSummary(
            stopped_lines=[],
            exposed_lines=[],
            total_output_loss_uph=0.0,
            revenue_at_risk_per_hr_inr=0.0,
            highest_order_urgency="Standard",
            max_urgency_weight=1.0,
            impacted_orders=[],
            estimated_downtime_min=15,
        )

    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            ProductionLine.id.in_(affected_line_ids),
        )
    ).all()
    orders = db.scalars(
        select(ProductionOrder).where(
            ProductionOrder.plant_id == plant_id,
            ProductionOrder.line_id.in_(affected_line_ids),
        )
    ).all()
    order_by_line = {o.line_id: o for o in orders}

    stopped: list[str] = []
    exposed: list[str] = []
    loss_uph = 0.0
    rev_hr = 0.0
    max_weight = 1.0
    highest_tier = "Standard"
    tier_rank = {"Standard": 1, "High": 2, "Critical": 3}
    impacted_orders: list[dict[str, Any]] = []

    for l in lines:
        if is_critical or l.status == "stopped":
            stopped.append(l.id)
            factor_loss = 1.0
        else:
            exposed.append(l.id)
            factor_loss = max(0.2, 1.0 - l.output_factor)
        loss_uph += round(l.rated_uph * factor_loss, 1)

        ord_rec = order_by_line.get(l.id)
        if ord_rec:
            rev_hr += round(ord_rec.revenue_per_hour_inr * factor_loss, 0)
            if ord_rec.urgency_weight > max_weight:
                max_weight = ord_rec.urgency_weight
            if tier_rank.get(ord_rec.urgency_tier, 1) > tier_rank.get(highest_tier, 1):
                highest_tier = ord_rec.urgency_tier
            hrs_to_due = max(0.0, (ensure_utc(ord_rec.due_utc) - ensure_utc(now_utc)).total_seconds() / 3600.0)
            impacted_orders.append(
                {
                    "order_id": ord_rec.id,
                    "order_code": ord_rec.order_code,
                    "line_id": l.id,
                    "customer": ord_rec.customer_name,
                    "product": ord_rec.product_name,
                    "remaining_qty": max(0, ord_rec.target_qty - ord_rec.completed_qty),
                    "urgency_tier": ord_rec.urgency_tier,
                    "urgency_weight": ord_rec.urgency_weight,
                    "hours_to_due": round(hrs_to_due, 1),
                    "revenue_at_risk_hr_inr": round(ord_rec.revenue_per_hour_inr * factor_loss, 0),
                }
            )

    return ProductionImpactSummary(
        stopped_lines=stopped,
        exposed_lines=exposed,
        total_output_loss_uph=round(loss_uph, 1),
        revenue_at_risk_per_hr_inr=round(rev_hr, 0),
        highest_order_urgency=highest_tier,
        max_urgency_weight=max_weight,
        impacted_orders=impacted_orders,
        estimated_downtime_min=45 if stopped else 20,
    )


def verify_production_recovery(
    db: Session,
    affected_line_ids: list[str],
    plant_id: str = "PL-01",
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """
    Independently verify that affected production lines have resumed output.
    If equipment recovered while production remains stopped, returns next_investigation guidance.
    """
    if not affected_line_ids:
        return True, [{"name": "No production lines affected", "ok": True, "detail": "N/A"}], None

    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            ProductionLine.id.in_(affected_line_ids),
        )
    ).all()

    checks: list[dict[str, Any]] = []
    all_resumed = True
    still_stopped: list[str] = []

    for l in lines:
        resumed = l.status == "running" and l.output_factor >= 0.85 and l.units_per_hour_actual >= l.rated_uph * 0.8
        if not resumed:
            all_resumed = False
            still_stopped.append(f"{l.id} ({l.status}, {l.units_per_hour_actual:.1f}/{l.rated_uph:.0f} {l.unit_name}/h)")
        checks.append(
            {
                "name": f"{l.id} output resumed",
                "ok": resumed,
                "detail": f"Status={l.status}, output={l.units_per_hour_actual:.1f}/{l.rated_uph:.0f} {l.unit_name}/h (factor {l.output_factor:.2f})"
                + (f" — {l.status_reason}" if l.status_reason else ""),
            }
        )

    next_inv = None
    if not all_resumed:
        next_inv = (
            f"Utilities pressure recovered, but production remains stopped/degraded on {', '.join(still_stopped)}. "
            "Route next investigation to line feeder panel, CNC/machine interlock reset, and operator readiness."
        )
    return all_resumed, checks, next_inv
