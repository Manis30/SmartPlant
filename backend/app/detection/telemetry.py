"""Persistent, hysteretic telemetry sentinel episodes over plant-mapped readings."""
from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.detection.signals import emit_sentinel_signal
from app.models import IncidentCase, Plant, SourceEvent, TagMapping, TelemetryReading
from app.services.config_service import get_threshold_map, valid_numeric_config

_MAX_TAGS = 250
_MAX_SAMPLES = 128
_LOAD = {"load", "kw", "power"}
_EQUIPMENT = {"vib", "vibration", "temp", "temperature", "press", "pressure", "flow", "current"}
_PF_UNITS = {"", "1", "pf", "ratio", "unitless", "dimensionless"}


@dataclass(frozen=True)
class TelemetryRule:
    detector: str
    domain: str
    low: float | None
    high: float | None
    hysteresis: float


def telemetry_rule(tag: TagMapping) -> TelemetryRule | None:
    metric = tag.metric_key.casefold()
    unit = tag.unit.strip().casefold()
    low, high = tag.warn_lo, tag.warn_hi
    band = tag.hysteresis
    if not math.isfinite(band) or band < 0:
        return None
    if metric in _LOAD and unit == "kw" and high is not None and math.isfinite(high) and 0 <= band < high:
        return TelemetryRule("energy_peak_risk", "energy", None, high, band)
    if metric == "pf" and unit in _PF_UNITS and low is not None and math.isfinite(low) and 0 < low < 1:
        if low + band <= 1:
            return TelemetryRule("power_factor_violation", "energy", low, None, band)
        return None
    if metric not in _EQUIPMENT or not unit or (low is None and high is None):
        return None
    if any(bound is not None and not math.isfinite(bound) for bound in (low, high)):
        return None
    if low is not None and high is not None and low + band >= high - band:
        return None
    return TelemetryRule("equipment_anomaly", "utilities", low, high, band)


def sustained_transition(
    readings: Sequence[TelemetryReading], *, rule: TelemetryRule, now: datetime, unit: str,
    active: bool, stale_after_s: int, persistence_s: int, after_ts: datetime | None = None,
) -> tuple[Literal["opened", "recovered"], list[TelemetryReading]] | None:
    """Use the newest uninterrupted qualifying suffix with distinct observation times."""
    if not readings or stale_after_s <= 0 or persistence_s <= 0:
        return None
    latest = ensure_utc(readings[0].ts_utc)
    if not 0 <= (now - latest).total_seconds() <= stale_after_s:
        return None
    matched: list[TelemetryReading] = []
    previous = None
    breach_side = None
    for reading in readings:
        observed = ensure_utc(reading.ts_utc)
        if after_ts is not None and observed <= after_ts:
            break
        if previous is not None and not 0 < (previous - observed).total_seconds() <= stale_after_s:
            break
        value = reading.value
        if reading.quality_flag != "good" or reading.unit != unit or value is None or not math.isfinite(value):
            break
        if rule.detector == "power_factor_violation" and not 0 <= value <= 1:
            break
        if rule.detector == "energy_peak_risk" and value < 0:
            break
        if active:
            matches = (
                (rule.low is None or value >= rule.low + rule.hysteresis)
                and (rule.high is None or value <= rule.high - rule.hysteresis)
            )
        else:
            side = "low" if rule.low is not None and value < rule.low else (
                "high" if rule.high is not None and value > rule.high else None
            )
            matches = side is not None and (not matched or side == breach_side)
            breach_side = side
        if not matches:
            break
        matched.append(reading)
        previous = observed
        if len(matched) >= 3 and (latest - observed).total_seconds() >= persistence_s:
            return ("recovered" if active else "opened"), matched
    return None


def _read_recent_samples(
    db: Session, tag: TagMapping, *, is_synthetic: bool, since: datetime,
) -> list[TelemetryReading]:
    query = select(TelemetryReading).where(
        TelemetryReading.plant_id == tag.plant_id, TelemetryReading.sensor_id == tag.id,
        TelemetryReading.asset_id == tag.asset_id, TelemetryReading.is_synthetic.is_(is_synthetic),
        TelemetryReading.ts_utc >= since,
    )
    if tag.connector_id is not None:
        query = query.where(
            TelemetryReading.source_system == f"OPC_UA:{tag.connector_id}",
            TelemetryReading.config_version == tag.config_version,
        )
    return list(db.scalars(query.order_by(TelemetryReading.ts_utc.desc(), TelemetryReading.id.desc())
                           .limit(_MAX_SAMPLES)))


def scan_telemetry_sentinels(db: Session, *, plant: Plant, now_utc: datetime) -> int:
    config = get_threshold_map(db, plant.id)
    setting = config.get("sentinel_telemetry_persistence_seconds")
    seconds = setting.value_num if setting else None
    if seconds is None or not valid_numeric_config("sentinel_telemetry_persistence_seconds", seconds):
        return 0
    now = ensure_utc(now_utc)
    tags = db.scalars(select(TagMapping).where(
        TagMapping.plant_id == plant.id,
        func.lower(TagMapping.metric_key).in_(sorted(_LOAD | _EQUIPMENT | {"pf"})),
        or_(TagMapping.warn_lo.is_not(None), TagMapping.warn_hi.is_not(None)),
    ).order_by(TagMapping.id).limit(_MAX_TAGS + 1)).all()
    if len(tags) > _MAX_TAGS:
        raise ValueError("Telemetry sentinel sweep exceeds its configured-tag capacity")

    count = 0
    for tag in tags:
        rule = telemetry_rule(tag)
        if rule is None or tag.stale_after_s <= 0:
            continue
        stream = f"sentinel:{rule.detector}:{tag.id}"
        previous = db.scalar(select(SourceEvent).where(
            SourceEvent.plant_id == plant.id, SourceEvent.source_domain == rule.domain,
            SourceEvent.source_id == stream, SourceEvent.is_synthetic.is_(plant.is_synthetic),
            SourceEvent.claims_idempotency_key.is_(True),
        ).order_by(SourceEvent.received_at_utc.desc(), SourceEvent.id.desc()).limit(1))
        readings = _read_recent_samples(
            db, tag, is_synthetic=plant.is_synthetic, since=now - timedelta(seconds=seconds + 2 * tag.stale_after_s),
        )
        transition = sustained_transition(
            readings, rule=rule, now=now, unit=tag.unit, stale_after_s=tag.stale_after_s,
            persistence_s=int(seconds), active=bool(previous and previous.payload.get("stage") == "opened"),
            after_ts=ensure_utc(previous.occurred_at_utc) if previous else None,
        )
        if transition is None:
            continue
        stage, samples = transition
        last, first = samples[0], samples[-1]
        stream_hash = hashlib.sha256(stream.encode()).hexdigest()
        count += emit_sentinel_signal(
            db, plant, domain=rule.domain, detector=rule.detector, stage=stage, now=now,
            key=f"sentinel:telemetry:{stream_hash}:{last.id}:{stage}",
            asset_id=tag.asset_id, zone_id=tag.zone_id, line_id=last.line_id, source_id=stream,
            observed_at=ensure_utc(last.ts_utc),
            evidence={
                "sensor_id": tag.id, "latest_value": last.value, "unit": tag.unit,
                "source_system": last.source_system,
                "reading_ids": [sample.id for sample in reversed(samples)],
                "window_start_utc": ensure_utc(first.ts_utc).isoformat(),
                "window_end_utc": ensure_utc(last.ts_utc).isoformat(),
                "warning_low": rule.low, "warning_high": rule.high, "hysteresis": rule.hysteresis,
                "persistence_seconds": seconds, "tag_config_version": tag.config_version,
            },
        )
    return count


def telemetry_verification_blockers(
    db: Session, *, case: IncidentCase, now_utc: datetime,
) -> list[dict[str, str]]:
    """Require a recorded return to band plus fresh same-mode evidence before case verification."""
    streams = db.scalars(select(SourceEvent).where(
        SourceEvent.plant_id == case.plant_id, SourceEvent.case_id == case.id,
        SourceEvent.is_synthetic.is_(case.is_synthetic),
        SourceEvent.idempotency_key.startswith("sentinel:telemetry:"),
        SourceEvent.claims_idempotency_key.is_(True),
    ).distinct(SourceEvent.source_id).order_by(
        SourceEvent.source_id, SourceEvent.occurred_at_utc.desc(), SourceEvent.id.desc(),
    )).all()
    if not streams:
        return []
    config = get_threshold_map(db, case.plant_id)
    setting = config.get("sentinel_telemetry_persistence_seconds")
    seconds = setting.value_num if setting else None
    valid_duration = seconds is not None and valid_numeric_config("sentinel_telemetry_persistence_seconds", seconds)
    now = ensure_utc(now_utc)
    blocked = []
    for stream in streams:
        reason = "telemetry_episode_still_open"
        if stream.payload.get("stage") == "recovered":
            evidence = stream.payload.get("evidence", {})
            tag = db.scalar(select(TagMapping).where(
                TagMapping.id == evidence.get("sensor_id"), TagMapping.plant_id == case.plant_id,
            ))
            rule = telemetry_rule(tag) if tag else None
            reason = "telemetry_recovery_evidence_unavailable"
            if tag and rule and rule.detector == stream.payload.get("detector") and valid_duration and seconds is not None:
                readings = _read_recent_samples(
                    db, tag, is_synthetic=case.is_synthetic, since=now - timedelta(seconds=seconds + 2 * tag.stale_after_s),
                )
                if sustained_transition(
                    readings, rule=rule, now=now, unit=tag.unit, active=True,
                    stale_after_s=tag.stale_after_s, persistence_s=int(seconds),
                ):
                    continue
        blocked.append({"source_event_id": stream.id, "reason": reason})
    return blocked
