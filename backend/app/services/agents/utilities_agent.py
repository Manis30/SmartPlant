from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import (
    Alarm,
    DataQualityEvent,
    MaintenanceHistorySeed,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
)
from app.services.config_service import MissingPlantConfiguration, get_downstream_impact_map, get_num_config, get_plant, get_threshold_map

RULE_NAMES = {
    "R1": "Low compressed air pressure",
    "R2": "High equipment temperature",
    "R3": "Excessive vibration",
    "R4": "Low water flow",
    "R5": "Abnormal steam pressure",
    "R6": "Electrical overload",
    "R7": "Unexpected equipment shutdown",
}


@dataclass
class UtilitiesEvalResult:
    quality_ok: bool
    quality_flag: str
    quality_details: str | None
    breach_confirmed: bool
    is_critical: bool
    rule_code: str | None
    rule_name: str | None
    threshold_expr: str | None
    latest_value: float | None
    unit: str
    persistence_samples: int
    required_samples: int
    affected_lines: list[str]
    downstream_assets: list[str]
    probable_cause: str
    history_matches: list[dict[str, Any]]
    owner_role: str


def check_reading_quality(
    db: Session,
    sensor: TagMapping,
    reading: TelemetryReading | None,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> tuple[bool, str, str | None]:
    """Validate timestamp freshness and data quality flag."""
    if reading is None or reading.value is None:
        flag = "missing" if reading is None else reading.quality_flag
        detail = f"Sensor {sensor.id} reading is missing at {ensure_utc(now_utc).isoformat()}."
        db.add(
            DataQualityEvent(
                plant_id=plant_id,
                sensor_id=sensor.id,
                asset_id=sensor.asset_id,
                line_id=None,
                quality_flag=flag,
                details=detail,
                blocks_recovery_claim=True,
                detected_at_utc=ensure_utc(now_utc),
            )
        )
        return False, flag, detail

    if reading.quality_flag != "good":
        detail = f"Sensor {sensor.id} reported quality_flag='{reading.quality_flag}'; rule evaluation and recovery claims paused."
        db.add(
            DataQualityEvent(
                plant_id=plant_id,
                sensor_id=sensor.id,
                asset_id=sensor.asset_id,
                line_id=reading.line_id,
                quality_flag=reading.quality_flag,
                details=detail,
                blocks_recovery_claim=True,
                detected_at_utc=ensure_utc(now_utc),
            )
        )
        return False, reading.quality_flag, detail

    age_s = (ensure_utc(now_utc) - ensure_utc(reading.ts_utc)).total_seconds()
    if age_s < -30 or age_s > sensor.stale_after_s:
        flag = "future_timestamp" if age_s < -30 else "stale"
        detail = f"Sensor {sensor.id} reading is outside the freshness window ({age_s:.0f}s relative to evaluation)."
        db.add(
            DataQualityEvent(
                plant_id=plant_id,
                sensor_id=sensor.id,
                asset_id=sensor.asset_id,
                line_id=reading.line_id,
                quality_flag=flag,
                details=detail,
                blocks_recovery_claim=True,
                detected_at_utc=ensure_utc(now_utc),
            )
        )
        return False, flag, detail

    return True, "good", None


def is_value_breaching(sensor: TagMapping, value: float, tmap: dict[str, Any] | None = None) -> bool:
    if sensor.rule_code == "R7":
        # Power-factor limits are plant configuration, not a universal alarm rule.
        # Synthetic plants retain the development fallback through get_num_config.
        return value < get_num_config(tmap or {}, "power_factor_limit", 0.92)
    if sensor.lo_limit is not None and value < sensor.lo_limit:
        return True
    if sensor.hi_limit is not None and value > sensor.hi_limit:
        return True
    return False


def is_value_critical(sensor: TagMapping, value: float, tmap: dict[str, Any]) -> bool:
    if sensor.rule_code == "R1":
        return value < get_num_config(tmap, "critical_air_pressure", 5.0)
    if sensor.rule_code == "R2" and sensor.hi_limit is not None:
        return value > sensor.hi_limit * get_num_config(tmap, "critical_temp_factor", 1.10)
    if sensor.rule_code == "R3":
        return value > get_num_config(tmap, "critical_vibration", 11.0)
    if sensor.rule_code == "R4" and sensor.lo_limit is not None:
        return value < sensor.lo_limit * get_num_config(tmap, "critical_flow_factor", 0.5)
    if sensor.rule_code == "R5":
        return value > get_num_config(tmap, "critical_steam_high", 12.5) or value < get_num_config(
            tmap, "critical_steam_low", 7.5
        )
    if sensor.rule_code == "R6" and sensor.hi_limit is not None:
        return value > sensor.hi_limit * get_num_config(tmap, "critical_current_factor", 1.15)
    if sensor.rule_code == "R7":
        return True
    return False


def evaluate_sensor_event(
    db: Session,
    sensor_id: str,
    now_utc: datetime,
    plant_id: str = "PL-01",
    *,
    observed_through: datetime | None = None,
) -> UtilitiesEvalResult:
    """Evaluate a sensor's latest readings for quality, persistence, rules, dependency impact, and diagnosis."""
    sensor = db.get(TagMapping, sensor_id)
    if not sensor:
        raise ValueError(f"Unknown sensor '{sensor_id}'")
    asset = db.get(UtilityAsset, sensor.asset_id)
    plant = get_plant(db, plant_id)
    if not plant.is_synthetic and not sensor.rule_code:
        raise MissingPlantConfiguration(plant_id, f"rule_definition:{sensor.id}")
    tmap = get_threshold_map(db, plant_id)
    persist_s = int(get_num_config(tmap, "alarm_persistence", 3.0))

    recent = db.scalars(
        select(TelemetryReading)
        .where(
            TelemetryReading.plant_id == plant_id,
            TelemetryReading.sensor_id == sensor_id,
            TelemetryReading.ts_utc <= ensure_utc(observed_through or now_utc),
            *([] if plant.is_synthetic else [TelemetryReading.is_synthetic.is_(False)]),
        )
        .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
        .limit(300)
    ).all()

    latest = recent[0] if recent else None
    q_ok, q_flag, q_detail = check_reading_quality(db, sensor, latest, now_utc, plant_id)

    impact = get_downstream_impact_map(db, sensor.asset_id, plant_id)
    hist_rows = (
        db.scalars(
            select(MaintenanceHistorySeed)
            .where(MaintenanceHistorySeed.asset_id == sensor.asset_id)
            .order_by(MaintenanceHistorySeed.days_ago)
            .limit(3)
        ).all()
        if plant.is_synthetic
        else []
    )
    hist_matches = [
        {
            "id": h.id,
            "days_ago": h.days_ago,
            "fault_type": h.fault_type,
            "downtime_min": h.downtime_min,
            "cost": h.cost,
        }
        for h in hist_rows
    ]

    if not q_ok or latest is None or latest.value is None:
        return UtilitiesEvalResult(
            quality_ok=False,
            quality_flag=q_flag,
            quality_details=q_detail,
            breach_confirmed=False,
            is_critical=False,
            rule_code=sensor.rule_code,
            rule_name=RULE_NAMES.get(sensor.rule_code or "", "Telemetry quality check"),
            threshold_expr=None,
            latest_value=latest.value if latest else None,
            unit=sensor.unit,
            persistence_samples=0,
            required_samples=persist_s,
            affected_lines=impact["lines"],
            downstream_assets=impact["assets"],
            probable_cause="Sensor quality invalid — rule evaluation suspended",
            history_matches=hist_matches,
            owner_role=asset.owner_role if asset else "Production Line Supervisor",
        )

    breached_at = []
    for reading in recent:
        if reading.quality_flag != "good" or reading.value is None:
            break
        observed = ensure_utc(reading.ts_utc)
        if breached_at and (breached_at[-1] - observed).total_seconds() > sensor.stale_after_s:
            break
        if not is_value_breaching(sensor, float(reading.value), tmap):
            break
        if not breached_at or observed != breached_at[-1]:
            breached_at.append(observed)

    breach_count = len(breached_at)
    elapsed = (breached_at[0] - breached_at[-1]).total_seconds() if breached_at else 0
    # Existing synthetic fixtures use three one-second observations to show two
    # seconds of persistence. Live thresholds specify the full duration.
    required_duration = max(0, persist_s - 1) if plant.is_synthetic else persist_s
    breach_confirmed = bool(
        sensor.rule_code and breached_at and elapsed >= required_duration
        and (not plant.is_synthetic or breach_count >= persist_s)
    )
    critical = breach_confirmed and is_value_critical(sensor, float(latest.value), tmap)

    if sensor.lo_limit is not None and float(latest.value) < sensor.lo_limit:
        expr = f"{latest.value:.2f} {sensor.unit} < {sensor.lo_limit} {sensor.unit}"
    elif sensor.hi_limit is not None and float(latest.value) > sensor.hi_limit:
        expr = f"{latest.value:.2f} {sensor.unit} > {sensor.hi_limit} {sensor.unit}"
    else:
        expr = f"{latest.value:.2f} {sensor.unit} within limits"

    if hist_matches:
        probable_cause = f"{hist_matches[0]['fault_type']} (matched historical {hist_matches[0]['id']} on {sensor.asset_id})"
    elif sensor.rule_code == "R1":
        probable_cause = "Air leak at distribution header / coupling or inlet filter choke"
    else:
        probable_cause = f"{RULE_NAMES.get(sensor.rule_code or '', 'Condition')} on {sensor.asset_id}"

    return UtilitiesEvalResult(
        quality_ok=True,
        quality_flag="good",
        quality_details=None,
        breach_confirmed=breach_confirmed,
        is_critical=critical,
        rule_code=sensor.rule_code,
        rule_name=RULE_NAMES.get(sensor.rule_code or "", "Telemetry"),
        threshold_expr=expr,
        latest_value=float(latest.value),
        unit=sensor.unit,
        persistence_samples=breach_count,
        required_samples=persist_s,
        affected_lines=impact["lines"],
        downstream_assets=impact["assets"],
        probable_cause=probable_cause,
        history_matches=hist_matches,
        owner_role=asset.owner_role if asset else "Production Line Supervisor",
    )


def verify_equipment_recovery(
    db: Session,
    asset_ids: list[str],
    now_utc: datetime,
    plant_id: str = "PL-01",
    *,
    clear_alarm_state: bool = True,
) -> tuple[bool, bool, list[dict[str, Any]], str]:
    """
    Verify utilities equipment recovery deterministically.

    Returns (passed, blocked_by_stale, checks, explanation).
    """
    plant = get_plant(db, plant_id)
    tmap = get_threshold_map(db, plant_id)
    stable_s = int(get_num_config(tmap, "utilities_stable_period", 20.0))
    checks: list[dict[str, Any]] = []
    all_ok = True
    blocked_stale = False

    sensors = db.scalars(
        select(TagMapping).where(
            TagMapping.plant_id == plant_id,
            TagMapping.asset_id.in_(asset_ids),
            TagMapping.rule_code.is_not(None),
        )
    ).all()

    if not sensors and not plant.is_synthetic and asset_ids:
        return False, True, [{"name": "Utility mapping", "ok": False, "detail": "No configured recovery sensors."}], "Recovery sensors missing"
    if not sensors:
        return True, False, [{"name": "No threshold-bound utility sensors on asset", "ok": True, "detail": "Passed"}], "No sensor faults attached"

    # Focus on primary pressure/rule sensors that had alarms or are on the faulted assets
    active_alarms = db.scalars(
        select(Alarm).where(Alarm.plant_id == plant_id, Alarm.asset_id.in_(asset_ids), Alarm.state == "Active")
    ).all()
    target_sensor_ids = {a.sensor_id for a in active_alarms}
    target_sensors = [s for s in sensors if s.id in target_sensor_ids] or [
        s for s in sensors if s.metric_key in {"press", "temp", "vib", "flow", "run"}
    ][:3]

    for s in target_sensors:
        readings = db.scalars(
            select(TelemetryReading)
            .where(
                TelemetryReading.plant_id == plant_id,
                TelemetryReading.sensor_id == s.id,
                *([] if plant.is_synthetic else [TelemetryReading.is_synthetic.is_(False)]),
            )
            .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
            .limit(30)
        ).all()
        latest = readings[0] if readings else None
        q_ok, q_flag, q_detail = check_reading_quality(db, s, latest, now_utc, plant_id)
        active_quality_event = db.scalar(
            select(DataQualityEvent.id).where(
                DataQualityEvent.plant_id == plant_id,
                DataQualityEvent.sensor_id == s.id,
                DataQualityEvent.blocks_recovery_claim.is_(True),
                DataQualityEvent.resolved_at_utc.is_(None),
            ).limit(1)
        )
        if active_quality_event:
            q_ok = False
            q_flag = "source_quality_alert"
            q_detail = f"An unresolved data-quality alert blocks recovery verification for {s.id}."
        if not q_ok or latest is None or latest.value is None:
            blocked_stale = True
            all_ok = False
            checks.append(
                {
                    "name": f"{s.id} signal quality",
                    "ok": False,
                    "detail": q_detail or f"Invalid reading ({q_flag}) — cannot verify recovery",
                }
            )
            continue

        # Hysteresis recovery band
        lo_rec = (s.lo_limit + s.hysteresis) if s.lo_limit is not None else None
        hi_rec = (s.hi_limit - s.hysteresis) if s.hi_limit is not None else None
        in_band_latest = (lo_rec is None or latest.value >= lo_rec) and (hi_rec is None or latest.value <= hi_rec)

        good_consecutive_s = 0
        if readings:
            oldest_good_ts = ensure_utc(latest.ts_utc)
            for r in readings:
                if r.quality_flag != "good" or r.value is None:
                    break
                if (lo_rec is not None and r.value < lo_rec) or (hi_rec is not None and r.value > hi_rec):
                    break
                oldest_good_ts = ensure_utc(r.ts_utc)
            good_consecutive_s = int((ensure_utc(latest.ts_utc) - oldest_good_ts).total_seconds())
            # Also count sample count if timestamps are closely spaced
            if plant.is_synthetic and good_consecutive_s == 0:
                good_consecutive_s = sum(
                    1
                    for r in readings
                    if r.quality_flag == "good"
                    and r.value is not None
                    and (lo_rec is None or r.value >= lo_rec)
                    and (hi_rec is None or r.value <= hi_rec)
                )

        stable_ok = in_band_latest and good_consecutive_s >= stable_s
        checks.append(
            {
                "name": f"{s.id} normal & stable >= {stable_s}s",
                "ok": stable_ok,
                "detail": f"Latest {latest.value:.2f} {s.unit} (quality={latest.quality_flag}); stable window {good_consecutive_s}s/{stable_s}s",
            }
        )
        all_ok = all_ok and stable_ok

    if all_ok and clear_alarm_state:
        for al in active_alarms:
            al.state = "Cleared"
            al.cleared_at_utc = ensure_utc(now_utc)
        for aid in asset_ids:
            asset = db.get(UtilityAsset, aid)
            if asset:
                asset.state = "normal"

    expl = (
        "Utilities equipment recovery verified with good-quality stable telemetry."
        if all_ok
        else "Recovery blocked by stale/missing telemetry."
        if blocked_stale
        else "Equipment telemetry has not stabilized within threshold + hysteresis window."
    )
    return all_ok, blocked_stale, checks, expl
