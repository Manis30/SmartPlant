from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    EnergyBaselineMv,
    LineBaselineSec,
    ProductionLine,
    TagMapping,
    TelemetryReading,
    WorkAction,
)
from app.services.agent_observability import record_agent_run, record_failed_agent_run_isolated
from app.services.config_service import (
    MissingPlantConfiguration,
    current_tariff_rate,
    get_meter_boundary,
    get_num_config,
    get_plant,
    get_threshold_map,
    next_prefixed_code,
)


@dataclass
class EnergyIdleAssessment:
    supported: bool
    reason: str
    total_idle_kw: float | None
    avoidable_kw: float | None
    est_kwh: float | None
    est_cost: float | None
    tariff_name: str | None
    tariff_rate: float | None
    per_line: list[dict[str, Any]]
    meter_boundaries_used: list[str]


def assess_idle_load_with_boundary(
    db: Session,
    line_ids: list[str],
    idle_minutes: float,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> EnergyIdleAssessment:
    """
    Calculate idle/standby waste ONLY where the configured meter boundary supports it
    and meter telemetry quality is 'good'.
    """
    plant = get_plant(db, plant_id)
    tmap = get_threshold_map(db, plant_id)
    if not plant.is_synthetic:
        from app.services.energy_intelligence import get_valid_energy_baseline, predict_baseline_kwh
        from app.services.idle_energy import IdleEvidenceUnavailable, measure_idle_window

        if not line_ids:
            return EnergyIdleAssessment(
                supported=False,
                reason="No production lines affected; live idle load calculation not applicable.",
                total_idle_kw=None, avoidable_kw=None, est_kwh=None, est_cost=None,
                tariff_name=None, tariff_rate=None, per_line=[], meter_boundaries_used=[],
            )
        end_dt = ensure_utc(now_utc)
        start_dt = end_dt - timedelta(minutes=max(5.0, min(120.0, idle_minutes)))
        total_idle_kw = 0.0
        avoidable_kw = 0.0
        total_kwh = 0.0
        total_cost = 0.0
        per_line_live: list[dict[str, Any]] = []
        boundaries_live: list[str] = []
        reasons_live: list[str] = []
        hours_win = max(1e-6, (end_dt - start_dt).total_seconds() / 3600.0)
        for lid in line_ids:
            baseline = get_valid_energy_baseline(db, plant_id=plant_id, line_id=lid, is_synthetic=False)
            if baseline is None:
                reasons_live.append(f"{lid}: valid regression baseline model missing")
                continue
            try:
                measured = measure_idle_window(
                    db, plant=plant, line_id=lid, start=start_dt, end=end_dt, now_utc=end_dt
                )
            except IdleEvidenceUnavailable as exc:
                reasons_live.append(f"{lid}: {exc}")
                continue
            expected_zero_kwh = predict_baseline_kwh(
                baseline, driver_values={"production_units": 0.0, "operating_hours": 0.0}
            )
            excess_kwh = max(0.0, float(measured["measured_kwh"]) - expected_zero_kwh)
            line_idle_kw = round(float(measured["measured_kwh"]) / hours_win, 2)
            line_avoid_kw = round(excess_kwh / hours_win, 2)
            total_idle_kw += line_idle_kw
            avoidable_kw += line_avoid_kw
            total_kwh += excess_kwh
            total_cost += float(measured["measured_cost"]) * (excess_kwh / max(1e-6, float(measured["measured_kwh"])))
            boundaries_live.extend(measured["meter_boundary_ids"])
            per_line_live.append({
                "line_id": lid,
                "baseline_model_id": baseline.id,
                "measured_kwh": measured["measured_kwh"],
                "expected_baseline_kwh": expected_zero_kwh,
                "avoidable_kwh": round(excess_kwh, 3),
                "standby_kw": line_idle_kw,
                "avoidable_kw": line_avoid_kw,
                "reading_quality": "good",
            })
        if not per_line_live:
            return EnergyIdleAssessment(
                supported=False,
                reason="Live avoidable idle energy unsupported: " + ("; ".join(reasons_live) or "missing metered window/baseline"),
                total_idle_kw=None, avoidable_kw=None, est_kwh=None, est_cost=None,
                tariff_name=None, tariff_rate=None, per_line=[], meter_boundaries_used=[],
            )
        return EnergyIdleAssessment(
            supported=True,
            reason=f"Live measured idle window against regression baseline ({', '.join(sorted(set(boundaries_live)))})",
            total_idle_kw=round(total_idle_kw, 2),
            avoidable_kw=round(avoidable_kw, 2),
            est_kwh=round(total_kwh, 2),
            est_cost=round(total_cost, 2),
            tariff_name="configured_tariff_window",
            tariff_rate=round(total_cost / total_kwh, 4) if total_kwh > 0 else None,
            per_line=per_line_live,
            meter_boundaries_used=sorted(set(boundaries_live)),
        )
    local_hour = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone)).hour
    tariff_name, rate = current_tariff_rate(db, local_hour, plant_id)

    if not line_ids:
        return EnergyIdleAssessment(
            supported=False,
            reason="No production lines affected; idle load calculation not applicable.",
            total_idle_kw=0.0,
            avoidable_kw=0.0,
            est_kwh=0.0,
            est_cost=0.0,
            tariff_name=tariff_name,
            tariff_rate=rate,
            per_line=[],
            meter_boundaries_used=[],
        )

    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            ProductionLine.id.in_(line_ids),
            ProductionLine.is_synthetic.is_(True),
        )
    ).all()

    total_idle_kw = 0.0
    avoidable_kw = 0.0
    per_line: list[dict[str, Any]] = []
    boundaries_used: list[str] = []
    unsupported_reasons: list[str] = []

    for line in lines:
        mb = get_meter_boundary(db, plant_id=plant_id, line_id=line.id)
        if not mb or not mb.supports_idle_calc:
            unsupported_reasons.append(f"{line.id}: meter boundary missing or does not support idle load")
            continue

        # Check latest meter load reading quality on the meter boundary's asset
        panel_tag = (
            db.scalar(
                select(TagMapping).where(
                    TagMapping.plant_id == plant_id,
                    TagMapping.asset_id == mb.asset_id,
                    TagMapping.metric_key == "load",
                )
            )
            if mb.asset_id
            else None
        )
        panel_sensor = panel_tag.id if panel_tag else f"S-L{line.short_code}-PNL-load"
        latest = db.scalar(
            select(TelemetryReading)
            .where(
                TelemetryReading.plant_id == plant_id,
                TelemetryReading.sensor_id == panel_sensor,
                TelemetryReading.is_synthetic.is_(True),
            )
            .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
        )
        if not latest or latest.quality_flag != "good" or latest.value is None:
            q = latest.quality_flag if latest else "missing"
            unsupported_reasons.append(f"{line.id} ({mb.meter_code}): reading quality '{q}' blocks idle claim")
            continue
        standby_kw = round(line.base_kw * line.standby_frac, 2)
        avoidable_fraction = get_num_config(tmap, "avoidable_standby_fraction", 0.80)
        avoid_kw = round(standby_kw * avoidable_fraction, 2)
        total_idle_kw += standby_kw
        avoidable_kw += avoid_kw
        boundaries_used.append(mb.meter_code)
        per_line.append(
            {
                "line_id": line.id,
                "meter_code": mb.meter_code,
                "standby_kw": standby_kw,
                "avoidable_kw": avoid_kw,
                "reading_quality": latest.quality_flag,
            }
        )

    if not per_line:
        return EnergyIdleAssessment(
            supported=False,
            reason="; ".join(unsupported_reasons) or "No valid meter boundary for idle load calculation.",
            total_idle_kw=0.0,
            avoidable_kw=0.0,
            est_kwh=0.0,
            est_cost=0.0,
            tariff_name=tariff_name,
            tariff_rate=rate,
            per_line=[],
            meter_boundaries_used=[],
        )

    hours = max(0.5, idle_minutes / 60.0)
    est_kwh = round(avoidable_kw * hours, 1)
    est_cost = round(est_kwh * rate, 0)
    note = f"Synthetic assumption using seeded standby power across {', '.join(boundaries_used)}"
    if unsupported_reasons:
        note += f" (excluded: {'; '.join(unsupported_reasons)})"

    return EnergyIdleAssessment(
        supported=True,
        reason=note,
        total_idle_kw=round(total_idle_kw, 2),
        avoidable_kw=round(avoidable_kw, 2),
        est_kwh=est_kwh,
        est_cost=est_cost,
        tariff_name=tariff_name,
        tariff_rate=rate,
        per_line=per_line,
        meter_boundaries_used=boundaries_used,
    )


def create_pending_mv_record(
    db: Session,
    *,
    case_id: str,
    line_id: str | None,
    asset_id: str | None,
    measure_type: str,
    est_kwh: float | None,
    est_cost: float | None,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> EnergyBaselineMv:
    """Create a pending M&V record; savings are NEVER marked verified at creation."""
    mb = get_meter_boundary(db, plant_id=plant_id, asset_id=asset_id, line_id=line_id)
    baseline_row = (
        db.scalar(
            select(LineBaselineSec).where(
                LineBaselineSec.plant_id == plant_id,
                LineBaselineSec.line_id == line_id,
            )
        )
        if line_id
        else None
    )
    plant = get_plant(db, plant_id)
    baseline_is_usable = bool(
        baseline_row
        and (
            plant.is_synthetic
            or (
                baseline_row.agreement_status == "customer_agreed"
                and baseline_row.effective_from_utc is not None
                and ensure_utc(baseline_row.effective_from_utc) <= ensure_utc(now_utc)
            )
        )
    )
    mv = EnergyBaselineMv(
        id=str(uuid.uuid4()),
        mv_code=next_prefixed_code(db, "MV-"),
        case_id=case_id,
        line_id=line_id,
        asset_id=asset_id,
        measure_type=measure_type,
        meter_boundary_id=mb.id if mb else None,
        est_kwh=round(est_kwh, 1) if est_kwh is not None else None,
        est_cost=round(est_cost, 0) if est_cost is not None else None,
        baseline_sec=baseline_row.baseline_sec if baseline_is_usable and baseline_row else None,
        window_start_utc=ensure_utc(now_utc),
        quality_passed=False,
        boundary_supported=bool(mb and mb.supports_mv),
        status="Pending",
    )
    db.add(mv)
    db.flush()
    return mv


def evaluate_energy_mv(
    db: Session,
    mv_id: str,
    now_utc: datetime,
    plant_id: str = "PL-01",
    force_insufficient_window: bool = False,
    *,
    parent_run_id: str | None = None,
    trigger_kind: str = "direct_mv_evaluation",
    expected_plant_id: str | None = None,
) -> EnergyBaselineMv:
    """
    Evaluate an Energy M&V record against comparable post-action window, meter boundary,
    and telemetry quality checks. Never verifies savings if quality or boundary checks fail.
    """
    run_started_utc = utcnow()
    try:
        return _evaluate_energy_mv_core(
            db,
            mv_id=mv_id,
            now_utc=now_utc,
            plant_id=plant_id,
            force_insufficient_window=force_insufficient_window,
            parent_run_id=parent_run_id,
            trigger_kind=trigger_kind,
            expected_plant_id=expected_plant_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=expected_plant_id or plant_id,
            agent_name="EnergyMvAgent",
            trigger_kind=trigger_kind,
            started_at_utc=run_started_utc,
            parent_run_id=parent_run_id,
            exc=exc,
            summary=f"Energy M&V evaluation failed before completion ({type(exc).__name__}).",
        )
        raise


def _evaluate_energy_mv_core(
    db: Session,
    mv_id: str,
    now_utc: datetime,
    plant_id: str = "PL-01",
    force_insufficient_window: bool = False,
    *,
    parent_run_id: str | None = None,
    trigger_kind: str = "direct_mv_evaluation",
    expected_plant_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> EnergyBaselineMv:
    from app.models import IncidentCase

    started_utc = run_started_utc or utcnow()
    mv = db.get(EnergyBaselineMv, mv_id)
    if not mv:
        raise ValueError(f"M&V record '{mv_id}' not found")
    parent_case = db.get(IncidentCase, mv.case_id)
    if expected_plant_id and (not parent_case or parent_case.plant_id != expected_plant_id):
        raise ValueError(f"M&V record '{mv_id}' not found for plant {expected_plant_id}")
    if parent_case:
        plant_id = parent_case.plant_id
    plant = get_plant(db, plant_id)

    def _trace_mv_result(failure_cat: str | None, outcome: str) -> EnergyBaselineMv:
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="EnergyMvAgent",
            trigger_kind=trigger_kind,
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="succeeded" if mv.status == "Verified" else "partial",
            parent_run_id=parent_run_id,
            case_id=mv.case_id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=[mv.mv_code],
            failure_category=failure_cat,
            retry_or_fallback_outcome=outcome,
            summary=f"Evaluated {mv.mv_code} ({mv.measure_type}) -> {mv.status}.",
        )
        return mv

    tmap = get_threshold_map(db, plant_id)
    min_samples = int(get_num_config(tmap, "min_mv_samples", 3.0))
    min_detectable_savings_kwh = get_num_config(tmap, "min_detectable_savings_kwh", 0.0)

    mb = get_meter_boundary(db, plant_id=plant_id, asset_id=mv.asset_id, line_id=mv.line_id)
    if not mb or not mb.supports_mv:
        mv.boundary_supported = False
        mv.quality_passed = False
        mv.status = "Rejected"
        mv.rejection_reason = (
            f"Meter boundary '{mb.meter_code if mb else 'none'}' does not support verified M&V savings."
        )
        mv.measured_savings_kwh = None
        mv.measured_savings = None
        mv.evaluated_at_utc = ensure_utc(now_utc)
        return _trace_mv_result("unsupported_meter_boundary", "savings_claim_rejected")

    mv.boundary_supported = True
    from app.models import EnergyMvWindowEvidence
    matched_windows = db.scalars(
        select(EnergyMvWindowEvidence).where(
            EnergyMvWindowEvidence.plant_id == plant_id,
            EnergyMvWindowEvidence.mv_id == mv.id,
            *([] if plant.is_synthetic else [EnergyMvWindowEvidence.is_synthetic.is_(False)]),
        ).order_by(EnergyMvWindowEvidence.window_start_utc)
    ).all()
    if matched_windows:
        by_type = {w.window_type: w for w in matched_windows}
        baseline = by_type.get("baseline")
        post = by_type.get("post_action")
        source_pair_complete = bool(
            baseline
            and post
            and all(
                (w.meter_service_account_id and w.production_service_account_id)
                or (
                    plant.is_synthetic
                    and w.is_synthetic
                    and w.meter_source_reference
                    and w.production_source_reference
                )
                for w in (baseline, post)
            )
        )
        if not baseline or not post or not source_pair_complete:
            mv.status = "Pending"
            mv.quality_passed = False
            mv.rejection_reason = "Comparable baseline and post-action windows are incomplete across meter and MES sources."
            mv.measured_savings_kwh = None
            mv.measured_savings = None
            mv.evaluated_at_utc = ensure_utc(now_utc)
            return _trace_mv_result("incomplete_comparable_window", "held_pending")
        if baseline.meter_quality_flag != "good" or post.meter_quality_flag != "good" or baseline.production_quality_flag != "good" or post.production_quality_flag != "good":
            mv.status = "Pending"
            mv.quality_passed = False
            mv.rejection_reason = "Matched meter or production window is degraded/bad; savings remain inconclusive until good-quality evidence arrives."
            mv.measured_savings_kwh = None
            mv.measured_savings = None
            mv.evaluated_at_utc = ensure_utc(now_utc)
            return _trace_mv_result("matched_window_quality_incomplete", "held_pending")
        base_hours = (ensure_utc(baseline.window_end_utc) - ensure_utc(baseline.window_start_utc)).total_seconds() / 3600.0
        post_hours = (ensure_utc(post.window_end_utc) - ensure_utc(post.window_start_utc)).total_seconds() / 3600.0
        duration_ratio = min(base_hours, post_hours) / max(base_hours, post_hours) if max(base_hours, post_hours) > 0 else 0.0
        conditions_match = (
            baseline.product_code == post.product_code
            and baseline.shift_code == post.shift_code
            and baseline.production_rate_band == post.production_rate_band
            and baseline.meter_boundary_id == post.meter_boundary_id
            and baseline.line_id == post.line_id == mv.line_id
            and duration_ratio >= 0.8
            and ensure_utc(baseline.window_end_utc) <= ensure_utc(post.window_start_utc)
        )
        completed_actions = db.scalars(select(WorkAction).where(
            WorkAction.case_id == mv.case_id,
            WorkAction.domain.in_(["energy", "utilities"]),
            WorkAction.status == "Completed",
            WorkAction.started_at_utc.is_not(None),
            WorkAction.completed_at_utc.is_not(None),
        ).order_by(desc(WorkAction.completed_at_utc))).all()
        action = completed_actions[0] if completed_actions else None
        line_baseline = db.scalar(select(LineBaselineSec).where(
            LineBaselineSec.plant_id == plant_id,
            LineBaselineSec.line_id == mv.line_id,
        ))
        baseline_agreed = bool(
            plant.is_synthetic
            or (
                line_baseline
                and line_baseline.agreement_status == "customer_agreed"
                and line_baseline.effective_from_utc
                and ensure_utc(line_baseline.effective_from_utc) <= ensure_utc(baseline.window_start_utc)
            )
        )
        conditions_match = conditions_match and bool(
            action
            and action.started_at_utc is not None
            and action.completed_at_utc is not None
            and baseline_agreed
            and ensure_utc(baseline.window_end_utc) <= ensure_utc(action.started_at_utc)
            and ensure_utc(post.window_start_utc) >= ensure_utc(action.completed_at_utc)
        )
        if not conditions_match or action is None or baseline.meter_kwh is None or post.meter_kwh is None:
            mv.status = "Pending"
            mv.quality_passed = False
            mv.rejection_reason = "Baseline and post-action windows do not match product, shift, rate band, meter boundary, line, duration, and ordering requirements."
            mv.measured_savings_kwh = None
            mv.measured_savings = None
            mv.evaluated_at_utc = ensure_utc(now_utc)
            return _trace_mv_result("conditions_not_matched", "held_pending")
        baseline_units = float(baseline.production_units or 0.0)
        post_units = float(post.production_units or 0.0)
        if baseline_units <= 0 or post_units <= 0 or baseline.meter_kwh <= 0 or post.meter_kwh <= 0:
            mv.status = "Pending"
            mv.quality_passed = False
            mv.rejection_reason = "Comparable windows need positive metered energy and produced units."
            mv.measured_savings_kwh = None
            mv.measured_savings = None
            mv.evaluated_at_utc = ensure_utc(now_utc)
            return _trace_mv_result("non_positive_window_measure", "held_pending")
        baseline_sec = float(baseline.meter_kwh) / baseline_units
        expected_post_kwh = baseline_sec * post_units
        savings_kwh = round(expected_post_kwh - float(post.meter_kwh), 3)
        mv.baseline_kwh = float(baseline.meter_kwh)
        mv.baseline_sec = baseline_sec
        mv.post_action_kwh = float(post.meter_kwh)
        mv.post_action_units = post_units
        mv.measured_savings_kwh = savings_kwh
        mv.measured_savings = None  # Monetary savings require tariff evidence for both windows.
        mv.window_start_utc = ensure_utc(post.window_start_utc)
        mv.window_end_utc = ensure_utc(post.window_end_utc)
        mv.evidence_ids = sorted({
            str(x) for x in (
                baseline.meter_source_reference, baseline.production_source_reference,
                post.meter_source_reference, post.production_source_reference,
            ) if x
        })
        mv.quality_passed = True
        mv.boundary_supported = True
        # A matched window with zero or negative savings is measured evidence,
        # not a verified benefit claim.
        detectable = savings_kwh > max(0.0, float(min_detectable_savings_kwh))
        mv.status = "Verified" if detectable else "Measured_NoSavings"
        mv.rejection_reason = (
            "Measured savings did not exceed the configured minimum detectable threshold."
            if not detectable else None
        )
        mv.methodology = (
            "Same-condition SEC comparison: (baseline meter kWh / baseline produced units) x "
            "post-action produced units - post-action meter kWh; product, shift, rate band, meter boundary, "
            "line, window duration, and chronology matched. "
            f"Minimum detectable savings threshold: {float(min_detectable_savings_kwh):.3f} kWh. "
            "Monetary value omitted without matched tariff evidence."
        )
        mv.evaluated_at_utc = ensure_utc(now_utc)
        return _trace_mv_result(None, "matched_window_savings_verified" if savings_kwh > 0 else "matched_window_no_savings")

    tag = (
        db.scalar(
            select(TagMapping).where(
                TagMapping.plant_id == plant_id,
                TagMapping.asset_id == mb.asset_id,
                TagMapping.metric_key == "load",
            )
        )
        if mb.asset_id
        else None
    )
    sensor_id = tag.id if tag else (f"S-{mb.asset_id}-load" if mb.asset_id else "S-EL-01-load")
    if not tag:
        tag = db.get(TagMapping, sensor_id)
    readings = db.scalars(
        select(TelemetryReading)
        .where(
            TelemetryReading.plant_id == plant_id,
            TelemetryReading.sensor_id == sensor_id,
            *([] if plant.is_synthetic else [TelemetryReading.is_synthetic.is_(False)]),
        )
        .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
        .limit(10)
    ).all()

    bad_readings = [r for r in readings[:min_samples] if r.quality_flag != "good" or r.value is None]
    if bad_readings:
        flags = sorted({r.quality_flag for r in bad_readings})
        mv.quality_passed = False
        mv.status = "Rejected"
        mv.rejection_reason = (
            f"Post-action meter readings on {sensor_id} failed data-quality check ({', '.join(flags)}); "
            "savings claim cannot be verified."
        )
        mv.measured_savings_kwh = None
        mv.measured_savings = None
        mv.evaluated_at_utc = ensure_utc(now_utc)
        return _trace_mv_result("mv_data_quality_rejected", "savings_claim_rejected")

    if readings and tag:
        age_s = (ensure_utc(now_utc) - ensure_utc(readings[0].ts_utc)).total_seconds()
        if age_s > tag.stale_after_s:
            mv.quality_passed = False
            mv.status = "Rejected"
            mv.rejection_reason = (
                f"Latest meter reading on {sensor_id} is stale ({age_s:.0f}s > {tag.stale_after_s}s); "
                "M&V rejected."
            )
            mv.measured_savings_kwh = None
            mv.measured_savings = None
            mv.evaluated_at_utc = ensure_utc(now_utc)
            return _trace_mv_result("stale_telemetry_data", "savings_claim_rejected")

    if force_insufficient_window or len(readings) < min_samples:
        mv.quality_passed = False
        mv.status = "Pending"
        mv.rejection_reason = (
            f"Comparable post-action window still accumulating ({len(readings)}/{min_samples} valid meter samples)."
        )
        mv.evaluated_at_utc = ensure_utc(now_utc)
        return _trace_mv_result("insufficient_mv_window", "held_pending")

    # Meter samples alone cannot establish savings. The current integrations do
    # not provide production quantities and a matched baseline window for these
    # exact timestamps, so keep the estimate pending until that evidence exists.
    mv.quality_passed = False
    mv.status = "Pending"
    mv.rejection_reason = (
        "Comparable-window evidence is incomplete. Actual production quantities and "
        "baseline meter readings aligned to the post-action timestamps are required."
    )
    mv.baseline_kwh = None
    mv.post_action_kwh = None
    mv.post_action_units = None
    mv.measured_savings_kwh = None
    mv.measured_savings = None
    mv.evaluated_at_utc = ensure_utc(now_utc)
    return _trace_mv_result("incomplete_comparable_window", "held_pending")


def compute_energy_overview(db: Session, now_utc: datetime, plant_id: str = "PL-01") -> dict[str, Any]:
    """Return SEC by line, PF status, tariff schedule, and M&V summary scoped to plant_id."""
    plant = get_plant(db, plant_id)
    local_hour = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone)).hour
    try:
        tariff_name, rate = current_tariff_rate(db, local_hour, plant_id)
    except MissingPlantConfiguration:
        tariff_name, rate = None, None
    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            *([] if plant.is_synthetic else [ProductionLine.is_synthetic.is_(False)]),
        )
    ).all()
    baselines = {
        b.line_id: b
        for b in db.scalars(select(LineBaselineSec).where(LineBaselineSec.plant_id == plant_id)).all()
    }
    pf_tags = db.scalars(
        select(TagMapping).where(TagMapping.plant_id == plant_id, TagMapping.metric_key == "pf")
    ).all()

    line_sec = []
    for line in lines:
        b = baselines.get(line.id)
        actual_sec = (
            round(line.current_kw / line.units_per_hour_actual, 3)
            if line.current_kw is not None and line.units_per_hour_actual > 0 else None
        )
        drift_pct = round(((actual_sec / b.baseline_sec) - 1.0) * 100.0, 2) if (
            actual_sec is not None and b and b.baseline_sec > 0
        ) else None
        line_sec.append(
            {
                "line_id": line.id,
                "name": line.name,
                "status": line.status,
                "current_kw": line.current_kw,
                "actual_sec": actual_sec,
                "baseline_sec": b.baseline_sec if b else None,
                "target_sec": b.target_sec if b else None,
                "drift_pct": drift_pct,
                "baseline_agreement_status": b.agreement_status if b else "missing",
                "baseline_source": b.baseline_source if b else None,
                "baseline_is_customer_agreed": bool(
                    b
                    and b.agreement_status == "customer_agreed"
                    and b.effective_from_utc is not None
                    and ensure_utc(b.effective_from_utc) <= ensure_utc(now_utc)
                ) if not plant.is_synthetic else bool(b),
            }
        )

    pf_list = []
    for t in pf_tags:
        r = db.scalar(
            select(TelemetryReading)
            .where(
                TelemetryReading.plant_id == plant_id,
                TelemetryReading.sensor_id == t.id,
                *([] if plant.is_synthetic else [TelemetryReading.is_synthetic.is_(False)]),
            )
            .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
        )
        pf_list.append(
            {
                "sensor_id": t.id,
                "asset_id": t.asset_id,
                "pf": round(float(r.value), 3) if r and r.value is not None else None,
                "quality_flag": r.quality_flag if r else "missing",
            }
        )

    from app.models import IncidentCase  # local import avoids cycle
    mvs = db.scalars(
        select(EnergyBaselineMv)
        .join(IncidentCase, EnergyBaselineMv.case_id == IncidentCase.id)
        .where(IncidentCase.plant_id == plant_id)
        .order_by(EnergyBaselineMv.mv_code.desc())
    ).all()
    return {
        "plant_id": plant_id,
        "currency_symbol": plant.currency_symbol,
        "currency_code": plant.currency_code,
        "current_tariff": {"name": tariff_name, "rate": rate, "rate_per_kwh": rate},
        "line_sec": line_sec,
        "power_factor": pf_list,
        "mv_records": mvs,
    }


def detect_energy_opportunities(db: Session, now_utc: datetime, plant_id: str = "PL-01") -> dict[str, Any]:
    """Detect configured SEC drift without creating a case or action."""
    plant = get_plant(db, plant_id)
    overview = compute_energy_overview(db, now_utc, plant_id=plant_id)
    tmap = get_threshold_map(db, plant_id)
    threshold = get_num_config(tmap, "energy_detection_drift_pct", 10.0)
    opportunities = []
    blocked = []
    for line in overview["line_sec"]:
        drift = line.get("drift_pct")
        if drift is None:
            blocked.append({"line_id": line["line_id"], "reason": "missing_current_or_agreed_baseline"})
        elif abs(float(drift)) >= threshold:
            opportunities.append({"line_id": line["line_id"], "drift_pct": drift, "value_stage": "estimated", "reason": "configured_SEC_drift_threshold_breached"})
    return {"plant_id": plant_id, "status": "detected" if opportunities else "ready_no_opportunity", "threshold_pct": threshold, "opportunities": opportunities, "blocked": blocked, "is_synthetic": plant.is_synthetic}
