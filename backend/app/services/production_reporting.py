"""Daily production monitoring report and consolidated production-loss investigation workflows."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    IncidentCase,
    LineBaselineSec,
    LineStateTransition,
    ProductionLine,
    ProductionOrder,
)
from app.schemas.contracts import (
    DailyProductionLineSummary,
    DailyProductionReportContract,
    DowntimeRecordContract,
)
from app.services.config_service import get_plant


def generate_daily_production_report(
    db: Session,
    *,
    plant_id: str,
    now_utc: datetime | None = None,
) -> DailyProductionReportContract:
    """Compile actual vs target line output, bottlenecks, and downtime records in plant-local time."""
    now = ensure_utc(now_utc or utcnow())
    plant = get_plant(db, plant_id)
    local_date = now.astimezone(ZoneInfo(plant.timezone)).date().isoformat()
    window_start = now - timedelta(hours=24)

    lines = db.scalars(
        select(ProductionLine)
        .where(ProductionLine.plant_id == plant_id, ProductionLine.is_synthetic.is_(plant.is_synthetic))
        .order_by(ProductionLine.id)
    ).all()
    orders = db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == plant_id)).all()
    transitions = db.scalars(
        select(LineStateTransition)
        .where(
            LineStateTransition.plant_id == plant_id,
            LineStateTransition.is_synthetic.is_(plant.is_synthetic),
            LineStateTransition.observed_at_utc >= window_start,
        )
        .order_by(desc(LineStateTransition.observed_at_utc))
        .limit(40)
    ).all()
    baselines = db.scalars(select(LineBaselineSec).where(LineBaselineSec.plant_id == plant_id)).all()
    open_cases = db.scalars(
        select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed").limit(20)
    ).all()

    line_summaries: list[DailyProductionLineSummary] = []
    bottlenecks: list[str] = []
    total_target = 0.0
    total_actual = 0.0

    for ln in lines:
        ln_orders = [o for o in orders if o.line_id == ln.id]
        target = sum([float(o.target_qty or 0.0) for o in ln_orders], 0.0) or float(ln.rated_uph or 0.0) * 8.0
        actual: float = sum([float(o.completed_qty or 0.0) for o in ln_orders], 0.0)
        if not ln_orders:
            actual = 0.0 if ln.status == "Stopped" else round(float(ln.rated_uph or 0.0) * (4.0 if ln.status == "Degraded" else 8.0), 2)
        variance = round(actual - target, 2)
        is_bottleneck = ln.status in {"Stopped", "Degraded"} or variance < -0.1 * max(target, 1.0)
        if is_bottleneck:
            bottlenecks.append(ln.id)
        total_target += target
        total_actual += actual
        line_summaries.append(
            DailyProductionLineSummary(
                line_id=ln.id,
                line_name=ln.name,
                status=ln.status,
                unit_name=ln.unit_name,
                target_units=round(target, 2),
                actual_units=round(actual, 2),
                variance_units=variance,
                rated_uph=round(float(ln.rated_uph or 0.0), 2),
                bottleneck=is_bottleneck,
                is_synthetic=ln.is_synthetic,
            )
        )

    downtime_records: list[DowntimeRecordContract] = []
    for tr in transitions:
        if tr.status in {"Stopped", "Degraded"}:
            dur = round(max(0.0, (now - ensure_utc(tr.observed_at_utc)).total_seconds() / 60.0), 2)
            downtime_records.append(
                DowntimeRecordContract(
                    line_id=tr.line_id,
                    started_at_utc=ensure_utc(tr.observed_at_utc),
                    duration_minutes=dur,
                    source_record_ids=[tr.id],
                    quality_flag=tr.quality_status,
                    is_synthetic=tr.is_synthetic,
                )
            )

    sec_vals = [float(b.baseline_sec) for b in baselines if b.baseline_sec is not None]
    energy_intensity = round(sum(sec_vals) / len(sec_vals), 4) if sec_vals else None
    total_var = round(total_actual - total_target, 2)
    summary = (
        f"Daily Production Report {local_date} ({plant_id}): "
        f"actual={round(total_actual, 2)}, target={round(total_target, 2)}, variance={total_var}, "
        f"bottlenecks={len(bottlenecks)}, open_cases={len(open_cases)}."
    )
    return DailyProductionReportContract(
        plant_id=plant_id,
        report_date_local=local_date,
        timezone=plant.timezone,
        lines=line_summaries,
        actual_units=round(total_actual, 2),
        target_units=round(total_target, 2),
        variance_units=total_var,
        bottleneck_lines=bottlenecks,
        downtime_records=downtime_records,
        open_cases=[{"case_id": c.id, "case_code": c.case_code, "status": c.status} for c in open_cases],
        energy_intensity_kwh_per_unit=energy_intensity,
        summary_text=summary,
        is_synthetic=plant.is_synthetic,
    )


def investigate_production_loss(
    db: Session,
    *,
    plant_id: str,
    case_id: str,
    actor: ActorContext,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run integrated Production Loss Investigation across reporting, Investigator, RCA, and What-If."""
    from app.agentic.investigator import investigate_case_bounded
    from app.services.rca_capa import build_cross_domain_rca
    from app.services.whatif_service import run_case_whatif_comparison

    now = ensure_utc(now_utc or utcnow())
    report = generate_daily_production_report(db, plant_id=plant_id, now_utc=now)
    inv = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=now, allow_llm=False)
    rca = build_cross_domain_rca(db, plant_id=plant_id, case_id=case_id, now_utc=now)
    whatif = run_case_whatif_comparison(db, plant_id=plant_id, case_id=case_id, now_utc=now)
    return {
        "case_id": case_id,
        "plant_id": plant_id,
        "requested_by_role": actor.role,
        "production_report": report.model_dump(mode="json"),
        "investigation": inv.model_dump(mode="json"),
        "rca": rca.model_dump(mode="json"),
        "whatif_options": whatif.model_dump(mode="json"),
        "advisory_only": True,
    }
