"""Evaluate a bounded history of observed recovery evidence."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import Alarm, IncidentCase, ProductionLine, RecoveryVerificationWindow, SourceEvent, TagMapping, TelemetryReading
from app.services.config_service import get_num_config, get_threshold_map

_MAX_ROWS = 1000


def assess_series(
    name: str,
    evidence: list[tuple[datetime, bool | None, str]],
    *,
    start: datetime,
    end: datetime,
    max_gap: int,
) -> dict[str, Any]:
    """Use true for recovered, false for relapse, and None for unusable evidence."""
    times = sorted({ensure_utc(row[0]) for row in evidence})
    reason = None
    if len(evidence) > _MAX_ROWS:
        reason = "observation_limit"
    elif any(row[1] is False for row in evidence):
        reason = "relapse"
    elif any(row[1] is None for row in evidence):
        reason = "poor_quality"
    elif len(times) < 2:
        reason = "insufficient_observations"
    else:
        gaps = [times[0] - start, end - times[-1], *(b - a for a, b in zip(times, times[1:], strict=False))]
        if any(gap.total_seconds() > max_gap for gap in gaps):
            reason = "observation_gap"
    return {
        "name": name, "ok": reason is None, "reason": reason,
        "evidence_ids": [row[2] for row in evidence[:_MAX_ROWS]],
        "observed_from_utc": times[0].isoformat() if times else None,
        "observed_to_utc": times[-1].isoformat() if times else None,
        "sample_count": len(evidence),
    }


def _production_is_running(event: SourceEvent, line: ProductionLine, *, min_factor: float, min_rate_fraction: float) -> bool | None:
    payload = event.payload or {}
    factor, units = payload.get("output_factor"), payload.get("units_per_hour_actual")
    if event.quality_status != "good" or not isinstance(factor, (float, int)) or not isinstance(units, (float, int)):
        return None
    return payload.get("status") == "running" and factor >= min_factor and units >= line.rated_uph * min_rate_fraction


def assess_recovery_history(
    db: Session, case: IncidentCase, window: RecoveryVerificationWindow, *, end: datetime,
) -> list[dict[str, Any]]:
    start = ensure_utc(window.started_at_utc)
    tmap = get_threshold_map(db, case.plant_id)
    min_factor = get_num_config(tmap, "recovery_min_output_factor", 0.85)
    min_rate_fraction = get_num_config(tmap, "recovery_min_rate_fraction", 0.8)
    run_state_min_value = get_num_config(tmap, "run_state_min_value", 0.5)
    checks = []
    for line_id in sorted(set(case.affected_lines or [])):
        line = db.get(ProductionLine, line_id)
        points = []
        if line and line.plant_id == case.plant_id and not line.is_synthetic:
            rows = db.scalars(select(SourceEvent).where(
                SourceEvent.plant_id == case.plant_id, SourceEvent.line_id == line.id,
                SourceEvent.source_domain == "production", SourceEvent.is_synthetic.is_(False),
                SourceEvent.dedupe_status == "accepted", SourceEvent.occurred_at_utc.between(start, end),
            ).order_by(SourceEvent.occurred_at_utc, SourceEvent.id).limit(_MAX_ROWS + 1)).all()
            points = [(row.occurred_at_utc, _production_is_running(row, line, min_factor=min_factor, min_rate_fraction=min_rate_fraction), row.id) for row in rows]
        checks.append(assess_series(f"{line_id} MES recovery history", points, start=start, end=end, max_gap=window.max_gap_seconds))

    alarm_sensors = db.scalars(select(Alarm.sensor_id).where(
        Alarm.plant_id == case.plant_id, Alarm.case_id == case.id,
    ).distinct().order_by(Alarm.sensor_id)).all()
    if case.primary_domain == "utilities" and not alarm_sensors:
        checks.append(assess_series("Utility alarm telemetry history", [], start=start, end=end, max_gap=window.max_gap_seconds))
    for sensor_id in alarm_sensors:
        sensor = db.get(TagMapping, sensor_id)
        points = []
        if sensor and sensor.plant_id == case.plant_id:
            low = sensor.lo_limit + sensor.hysteresis if sensor.lo_limit is not None else None
            high = sensor.hi_limit - sensor.hysteresis if sensor.hi_limit is not None else None
            readings = db.scalars(select(TelemetryReading).where(
                TelemetryReading.plant_id == case.plant_id, TelemetryReading.sensor_id == sensor_id,
                TelemetryReading.is_synthetic.is_(False), TelemetryReading.ts_utc.between(start, end),
            ).order_by(TelemetryReading.ts_utc, TelemetryReading.id).limit(_MAX_ROWS + 1)).all()
            for row in readings:
                good = None if row.quality_flag != "good" or row.value is None else (
                    (low is None or row.value >= low) and (high is None or row.value <= high)
                    and (sensor.rule_code != "R7" or row.value >= run_state_min_value)
                )
                points.append((row.ts_utc, good, str(row.id)))
        checks.append(assess_series(f"{sensor_id} continuous recovery", points, start=start, end=end, max_gap=window.max_gap_seconds))
    return checks
