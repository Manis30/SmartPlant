"""Measured stopped-line electricity and separately labeled reference comparisons."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import LineStateTransition, MeterBoundary, Plant, ProductionLine, SourceEvent, TagMapping, TariffSchedule, TelemetryReading
from app.services.config_service import get_threshold_map, valid_numeric_config

_LIMIT = 512


class IdleEvidenceUnavailable(ValueError):
    """A bounded window cannot be measured from the available evidence."""


@dataclass(frozen=True)
class Segment:
    start: datetime
    end: datetime
    start_kw: float
    end_kw: float

    def energy_between(self, start: datetime, end: datetime) -> float:
        length = (self.end - self.start).total_seconds()
        left = (start - self.start).total_seconds() / length
        right = (end - self.start).total_seconds() / length
        change = self.end_kw - self.start_kw
        return (self.start_kw * 2 + change * (left + right)) / 2 * (end - start).total_seconds() / 3600


def metered_segments(
    readings: list[TelemetryReading], start: datetime, end: datetime, max_gap_seconds: int,
) -> list[Segment]:
    if len(readings) < 2 or ensure_utc(readings[0].ts_utc) > start or ensure_utc(readings[-1].ts_utc) < end:
        raise IdleEvidenceUnavailable("meter_window_not_bracketed")
    for row in readings:
        if (
            row.unit.strip().casefold() != "kw" or row.quality_flag != "good" or row.value is None
            or not math.isfinite(row.value) or row.value < 0
        ):
            raise IdleEvidenceUnavailable("meter_quality_or_unit_invalid")
    segments = []
    for left, right in zip(readings, readings[1:], strict=False):
        if left.value is None or right.value is None:
            raise IdleEvidenceUnavailable("meter_quality_or_unit_invalid")
        a, b = ensure_utc(left.ts_utc), ensure_utc(right.ts_utc)
        if not 0 < (b - a).total_seconds() <= max_gap_seconds:
            raise IdleEvidenceUnavailable("meter_observation_gap_or_duplicate")
        if b > start and a < end:
            segments.append(Segment(a, b, float(left.value), float(right.value)))
    return segments


def _rate_at(tariffs: list[TariffSchedule], local_hour: int) -> TariffSchedule:
    matches = []
    for row in tariffs:
        if not 0 <= row.from_hour < 24 or not 0 <= row.to_hour <= 24 or row.from_hour == row.to_hour:
            continue
        covers = (row.from_hour <= local_hour < row.to_hour) if row.from_hour < row.to_hour else (
            local_hour >= row.from_hour or local_hour < row.to_hour
        )
        if covers:
            matches.append(row)
    if len(matches) != 1 or not math.isfinite(matches[0].rate_per_kwh):
        raise IdleEvidenceUnavailable("tariff_coverage_incomplete_or_ambiguous")
    return matches[0]


def price_segments(
    segments: list[Segment], start: datetime, end: datetime, tariffs: list[TariffSchedule], timezone: str,
) -> tuple[float, list[str]]:
    cost = 0.0
    tariff_ids = set()
    zone = ZoneInfo(timezone)
    for segment in segments:
        left, end_at = max(start, segment.start), min(end, segment.end)
        while left < end_at:
            # Current tariff schedules use local hours. UTC minute boundaries
            # split half-hour offsets and local clock changes without averaging prices.
            right = min(end_at, left.replace(second=0, microsecond=0) + timedelta(minutes=1))
            row = _rate_at(tariffs, left.astimezone(zone).hour)
            tariff_ids.add(row.id)
            cost += segment.energy_between(left, right) * row.rate_per_kwh
            left = right
    return cost, sorted(tariff_ids)


def _bracketed(db: Session, query, timestamp, identity, start: datetime, end: datetime):
    # Fetch the nearest timestamps, then all rows at the endpoints so ambiguous
    # timestamps cannot silently collapse into one selected observation.
    left = db.scalar(query.with_only_columns(timestamp).where(timestamp <= start).order_by(timestamp.desc()).limit(1))
    right = db.scalar(query.with_only_columns(timestamp).where(timestamp >= end).order_by(timestamp).limit(1))
    if left is None or right is None:
        raise IdleEvidenceUnavailable("observation_window_not_bracketed")
    rows = list(db.scalars(query.where(timestamp.between(left, right)).order_by(timestamp, identity).limit(_LIMIT + 1)))
    if len(rows) > _LIMIT:
        raise IdleEvidenceUnavailable("observation_window_exceeds_sample_limit")
    return rows


def measure_idle_window(
    db: Session, *, plant: Plant, line_id: str, start: datetime, end: datetime, now_utc: datetime,
) -> dict:
    start, end, now = map(ensure_utc, (start, end, now_utc))
    if not now - timedelta(days=30) <= start < end <= now or end - start > timedelta(hours=2):
        raise IdleEvidenceUnavailable("measurement_window_outside_supported_bounds")
    line = db.scalar(select(ProductionLine).where(
        ProductionLine.plant_id == plant.id, ProductionLine.id == line_id,
        ProductionLine.is_synthetic.is_(plant.is_synthetic),
    ))
    if line is None:
        raise IdleEvidenceUnavailable("line_unavailable")
    meters = list(db.scalars(select(MeterBoundary).where(
        MeterBoundary.plant_id == plant.id, MeterBoundary.line_id == line_id,
        MeterBoundary.boundary_type == "line_feeder", MeterBoundary.supports_idle_calc.is_(True),
        MeterBoundary.asset_id.is_not(None),
    ).limit(2)))
    if len(meters) != 1:
        raise IdleEvidenceUnavailable("unique_line_meter_boundary_required")
    meter = meters[0]
    tags = list(db.scalars(select(TagMapping).where(
        TagMapping.plant_id == plant.id, TagMapping.asset_id == meter.asset_id,
        func.lower(TagMapping.metric_key).in_(("load", "kw", "power")),
        func.lower(func.trim(TagMapping.unit)) == "kw",
    ).limit(2)))
    if len(tags) != 1 or not 0 < tags[0].stale_after_s <= 3600:
        raise IdleEvidenceUnavailable("unique_kw_tag_with_freshness_configuration_required")
    tag = tags[0]
    observed = select(TelemetryReading).where(
        TelemetryReading.plant_id == plant.id, TelemetryReading.asset_id == meter.asset_id,
        TelemetryReading.sensor_id == tag.id, TelemetryReading.is_synthetic.is_(plant.is_synthetic),
        TelemetryReading.ts_utc <= now,
    )
    readings = _bracketed(db, observed, TelemetryReading.ts_utc, TelemetryReading.id, start, end)
    segments = metered_segments(readings, start, end, tag.stale_after_s)
    config = get_threshold_map(db, plant.id)
    gap_setting = config.get("energy_idle_mes_max_gap_seconds")
    max_gap = gap_setting.value_num if gap_setting else None
    if max_gap is None or not valid_numeric_config("energy_idle_mes_max_gap_seconds", max_gap):
        raise IdleEvidenceUnavailable("mes_observation_gap_configuration_missing")
    mes_query = select(LineStateTransition).join(SourceEvent).where(
        LineStateTransition.plant_id == plant.id, LineStateTransition.line_id == line_id,
        LineStateTransition.is_synthetic.is_(plant.is_synthetic), LineStateTransition.observed_at_utc <= now,
        SourceEvent.plant_id == plant.id, SourceEvent.is_synthetic.is_(plant.is_synthetic),
        SourceEvent.line_id == line_id, SourceEvent.source_domain == "production",
        SourceEvent.dedupe_status == "accepted",
    )
    mes = _bracketed(db, mes_query, LineStateTransition.observed_at_utc, LineStateTransition.id, start, end)
    if any(not 0 < (b.observed_at_utc - a.observed_at_utc).total_seconds() <= max_gap for a, b in zip(mes, mes[1:], strict=False)):
        raise IdleEvidenceUnavailable("mes_observation_gap_or_duplicate")
    mode = {(row.planned_stop, row.stop_reason_code) for row in mes}
    if len(mode) != 1 or any(
        row.quality_status != "good" or row.status != "stopped" or row.units_per_hour_actual != 0
        or row.planned_stop is None or not row.stop_reason_code
        for row in mes
    ):
        raise IdleEvidenceUnavailable("stopped_line_condition_not_confirmed")
    if any(
        len({getattr(row, counter) for row in mes}) > 1
        for counter in ("good_units_total", "scrap_units_total")
    ):
        raise IdleEvidenceUnavailable("mes_counters_do_not_confirm_no_output")
    tariff_rows = list(db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant.id).limit(101)))
    pricing_reason = None
    cost = None
    tariff_ids: list[str] = []
    try:
        if not plant.currency_code or len(tariff_rows) > 100:
            raise IdleEvidenceUnavailable("tariff_or_currency_configuration_unavailable")
        cost, tariff_ids = price_segments(segments, start, end, tariff_rows, plant.timezone)
    except IdleEvidenceUnavailable as exc:
        pricing_reason = str(exc)
    return {
        "line_id": line.id, "meter_boundary_id": meter.id, "meter_code": meter.meter_code, "sensor_id": tag.id,
        "window_start_utc": start.isoformat(), "window_end_utc": end.isoformat(),
        "window_seconds": (end - start).total_seconds(), "is_synthetic": plant.is_synthetic,
        "value_stage": "measured", "metered_idle_kwh": round(sum(
            segment.energy_between(max(start, segment.start), min(end, segment.end)) for segment in segments
        ), 6),
        "measurement_method": "trapezoidal_integral_of_observed_kw",
        "reading_ids": [row.id for row in readings], "mes_source_event_ids": [row.source_event_id for row in mes],
        "planned_stop": mes[0].planned_stop, "stop_reason_code": mes[0].stop_reason_code,
        "tariff_cost_estimate": round(cost, 4) if cost is not None else None,
        "tariff_cost_stage": "estimated" if cost is not None else "unavailable",
        "tariff_cost_reason": pricing_reason, "tariff_ids": tariff_ids,
        "currency_code": plant.currency_code if cost is not None else None,
    }
