"""Daily production monitoring report and consolidated production-loss investigation workflows."""
from __future__ import annotations

from datetime import datetime, time as dt_time, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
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


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> float:
    """Merge overlapping UTC intervals and return total non-overlapping minutes."""
    valid = [(s, e) for s, e in intervals if e > s]
    if not valid:
        return 0.0
    valid.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[datetime, datetime]] = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return round(sum((e - s).total_seconds() / 60.0 for s, e in merged), 2)


def generate_daily_production_report(
    db: Session,
    *,
    plant_id: str,
    now_utc: datetime | None = None,
    window_start_utc: datetime | None = None,
) -> DailyProductionReportContract:
    """Compile actual vs target line output, merged downtime, and OEE in plant-local calendar boundaries."""
    now = ensure_utc(now_utc or utcnow())
    plant = get_plant(db, plant_id)
    tz = ZoneInfo(plant.timezone)
    local_now = now.astimezone(tz)
    local_date = local_now.date().isoformat()
    day_start_utc = (
        ensure_utc(window_start_utc)
        if window_start_utc is not None
        else datetime.combine(local_now.date(), dt_time.min, tzinfo=tz).astimezone(timezone.utc)
    )
    elapsed_hours = max(0.0, (now - day_start_utc).total_seconds() / 3600.0)

    lines = db.scalars(
        select(ProductionLine)
        .where(ProductionLine.plant_id == plant_id, ProductionLine.is_synthetic.is_(plant.is_synthetic))
        .order_by(ProductionLine.id)
    ).all()
    orders = db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == plant_id)).all()
    raw_transitions = db.scalars(
        select(LineStateTransition)
        .where(
            LineStateTransition.plant_id == plant_id,
            LineStateTransition.is_synthetic.is_(plant.is_synthetic),
            LineStateTransition.observed_at_utc >= day_start_utc,
            LineStateTransition.observed_at_utc <= now,
        )
        .order_by(LineStateTransition.observed_at_utc.asc(), LineStateTransition.id.asc())
        .limit(500)
    ).all()
    baselines = db.scalars(select(LineBaselineSec).where(LineBaselineSec.plant_id == plant_id)).all()
    open_cases = db.scalars(
        select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed").limit(20)
    ).all()

    # Deduplicate identical timestamp/counter/state transition observations
    seen_obs: set[tuple[str, datetime, str | None, int | None, int | None]] = set()
    transitions: list[LineStateTransition] = []
    for tr in raw_transitions:
        obs_ts = ensure_utc(tr.observed_at_utc)
        dedupe_sig = (tr.line_id, obs_ts, tr.status, tr.good_units_total, tr.scrap_units_total)
        if dedupe_sig in seen_obs:
            continue
        seen_obs.add(dedupe_sig)
        transitions.append(tr)

    line_summaries: list[DailyProductionLineSummary] = []
    bottlenecks: list[str] = []
    downtime_records: list[DowntimeRecordContract] = []
    all_stop_intervals: list[tuple[datetime, datetime]] = []
    total_target = 0.0
    measured_actual_sum = 0.0
    lines_with_actual = 0

    for ln in lines:
        ln_orders = [o for o in orders if o.line_id == ln.id]
        # Targets come from reviewed order targets or rated line rate over plant-local shift window
        shift_hours_window = min(24.0, max(1.0, elapsed_hours)) if elapsed_hours > 0 else 8.0
        target = sum([float(o.target_qty or 0.0) for o in ln_orders], 0.0) or round(float(ln.rated_uph or 0.0) * shift_hours_window, 2)
        ln_trans = [t for t in transitions if t.line_id == ln.id]

        # Build downtime intervals on this line across consecutive transitions within [day_start_utc, now]
        ln_intervals: list[tuple[datetime, datetime]] = []
        for idx, tr in enumerate(ln_trans):
            if tr.status not in {"Stopped", "Degraded"}:
                continue
            start_ts = max(day_start_utc, ensure_utc(tr.observed_at_utc))
            end_ts = (
                ensure_utc(ln_trans[idx + 1].observed_at_utc)
                if idx + 1 < len(ln_trans)
                else now
            )
            end_ts = min(now, end_ts)
            if end_ts > start_ts:
                ln_intervals.append((start_ts, end_ts))
                all_stop_intervals.append((start_ts, end_ts))
                downtime_records.append(
                    DowntimeRecordContract(
                        line_id=tr.line_id,
                        started_at_utc=start_ts,
                        ended_at_utc=end_ts,
                        duration_minutes=round((end_ts - start_ts).total_seconds() / 60.0, 2),
                        source_record_ids=[tr.id],
                        quality_flag=tr.quality_status,
                        is_synthetic=tr.is_synthetic,
                    )
                )
        ln_downtime_min = _merge_intervals(ln_intervals)

        # Derive shift good/scrap/actual strictly from opening & closing counters or good interval observations
        # Never infer daily output directly from cumulative lifetime ProductionOrder.completed_qty.
        good_counter_rows = [t for t in ln_trans if t.good_units_total is not None and t.quality_status != "bad"]
        scrap_counter_rows = [t for t in ln_trans if t.scrap_units_total is not None and t.quality_status != "bad"]
        good_units: float | None = None
        scrap_units: float | None = None
        actual: float | None = None
        basis: Literal["interval_counter", "estimated_rate", "unavailable_cumulative_only"] = "unavailable_cumulative_only"

        if len(good_counter_rows) >= 2:
            delta_good = int(good_counter_rows[-1].good_units_total or 0) - int(good_counter_rows[0].good_units_total or 0)
            if delta_good >= 0:
                good_units = float(delta_good)
                actual = good_units
                basis = "interval_counter"
        elif any(t.units_per_hour_actual is not None and t.quality_status != "bad" for t in ln_trans) and elapsed_hours > 0:
            rates = [float(t.units_per_hour_actual) for t in ln_trans if t.units_per_hour_actual is not None and t.quality_status != "bad"]
            avg_uph = sum(rates) / len(rates)
            run_hours = max(0.0, elapsed_hours - (ln_downtime_min / 60.0))
            actual = round(avg_uph * run_hours, 2)
            basis = "estimated_rate"

        if len(scrap_counter_rows) >= 2:
            delta_scrap = int(scrap_counter_rows[-1].scrap_units_total or 0) - int(scrap_counter_rows[0].scrap_units_total or 0)
            if delta_scrap >= 0:
                scrap_units = float(delta_scrap)

        variance: float | None = round(actual - target, 2) if actual is not None else None
        oee_payload: dict[str, Any] | None = None
        if (
            actual is not None
            and good_units is not None
            and scrap_units is not None
            and (good_units + scrap_units) > 0
            and elapsed_hours > 0
            and float(ln.rated_uph or 0.0) > 0
        ):
            planned_min = elapsed_hours * 60.0
            run_min = max(0.0, planned_min - ln_downtime_min)
            availability = min(1.0, run_min / planned_min) if planned_min > 0 else 0.0
            run_hours = run_min / 60.0
            total_produced = good_units + scrap_units
            performance = min(1.5, (total_produced / run_hours) / float(ln.rated_uph)) if run_hours > 0 else 0.0
            quality = good_units / total_produced if total_produced > 0 else 0.0
            oee_payload = {
                "oee": round(availability * performance * quality, 4),
                "availability": round(availability, 4),
                "performance": round(performance, 4),
                "quality": round(quality, 4),
                "good_units": good_units,
                "scrap_units": scrap_units,
                "downtime_minutes": ln_downtime_min,
            }

        is_bottleneck = (
            ln.status in {"Stopped", "Degraded"}
            or ln_downtime_min > 0
            or (variance is not None and variance < -0.1 * max(target, 1.0))
        )
        if is_bottleneck:
            bottlenecks.append(ln.id)
        total_target += target
        if actual is not None:
            measured_actual_sum += actual
            lines_with_actual += 1
        line_summaries.append(
            DailyProductionLineSummary(
                line_id=ln.id,
                line_name=ln.name,
                status=ln.status,
                unit_name=ln.unit_name,
                target_units=round(target, 2),
                actual_units=round(actual, 2) if actual is not None else None,
                variance_units=variance,
                good_units=good_units,
                scrap_units=scrap_units,
                downtime_minutes=ln_downtime_min,
                measurement_basis=basis,
                oee=oee_payload,
                rated_uph=round(float(ln.rated_uph or 0.0), 2),
                bottleneck=is_bottleneck,
                is_synthetic=ln.is_synthetic,
            )
        )

    merged_downtime = _merge_intervals(all_stop_intervals)
    sec_vals = [float(b.baseline_sec) for b in baselines if b.baseline_sec is not None]
    energy_intensity = round(sum(sec_vals) / len(sec_vals), 4) if sec_vals else None
    total_actual_out: float | None = round(measured_actual_sum, 2) if lines_with_actual > 0 else None
    total_var: float | None = round(measured_actual_sum - total_target, 2) if total_actual_out is not None else None
    actual_basis = (
        "interval_counter"
        if lines and lines_with_actual == len(lines) and all(s.measurement_basis == "interval_counter" for s in line_summaries)
        else "partial_measured_or_estimated"
        if lines_with_actual > 0
        else "unavailable_cumulative_only"
    )
    summary = (
        f"Daily Production Report {local_date} ({plant_id}): "
        f"actual={total_actual_out if total_actual_out is not None else 'unavailable'}, "
        f"target={round(total_target, 2)}, variance={total_var if total_var is not None else 'unavailable'}, "
        f"merged_downtime_min={merged_downtime}, bottlenecks={len(bottlenecks)}, open_cases={len(open_cases)}."
    )
    return DailyProductionReportContract(
        plant_id=plant_id,
        report_date_local=local_date,
        timezone=plant.timezone,
        measurement_window_start_utc=day_start_utc,
        measurement_window_end_utc=now,
        lines=line_summaries,
        actual_units=total_actual_out,
        target_units=round(total_target, 2),
        variance_units=total_var,
        actual_units_basis=actual_basis,
        overlapping_downtime_merged_minutes=merged_downtime,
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
    """Run integrated Production Loss Investigation across reporting, Investigator, RCA, What-If, and NCR gating."""
    from app.agentic.investigator import investigate_case_bounded
    from app.services.ncr_workflow import should_open_ncr_for_production_loss
    from app.services.rca_capa import build_cross_domain_rca
    from app.services.whatif_service import run_case_whatif_comparison

    now = ensure_utc(now_utc or utcnow())
    report = generate_daily_production_report(db, plant_id=plant_id, now_utc=now)
    inv = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=now, allow_llm=False)
    rca = build_cross_domain_rca(db, plant_id=plant_id, case_id=case_id, now_utc=now)
    whatif = run_case_whatif_comparison(db, plant_id=plant_id, case_id=case_id, now_utc=now)
    ncr_gate = should_open_ncr_for_production_loss(
        db, plant_id=plant_id, case_id=case_id, report=report,
    )
    return {
        "case_id": case_id,
        "plant_id": plant_id,
        "requested_by_role": actor.role,
        "production_report": report.model_dump(mode="json"),
        "investigation": inv.model_dump(mode="json"),
        "rca": rca.model_dump(mode="json"),
        "whatif_options": whatif.model_dump(mode="json"),
        "ncr_recommended": ncr_gate["ncr_recommended"],
        "ncr_gate_reason": ncr_gate["reason"],
        "advisory_only": True,
    }
