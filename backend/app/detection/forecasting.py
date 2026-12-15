"""Deterministic forecasting, leak, standby-waste, and forward coverage Sentinels (no LLM)."""
from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

from app.detection.registry import DetectionCandidate, Detector, detector_registry
from app.detection.statistical import detect_data_quality, detect_energy_peak, robust_z_score


def linear_slope(values: list[float]) -> float | None:
    n = len(values)
    if n < 3:
        return None
    xs = [float(i) for i in range(n)]
    mean_x = (n - 1) / 2.0
    mean_y = sum(values) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0.0:
        return 0.0
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, values, strict=True))
    return round(num / denom, 6)


def seasonal_schedule_forecast_kw(
    *,
    hourly_baseline_kw: list[float],
    scheduled_output_units_per_hour: float,
    baseline_units_per_hour: float,
    sec_kwh_per_unit: float,
) -> float | None:
    if not hourly_baseline_kw or baseline_units_per_hour < 0 or sec_kwh_per_unit < 0:
        return None
    seasonal_kw = median(hourly_baseline_kw)
    delta_units = max(0.0, scheduled_output_units_per_hour - baseline_units_per_hour)
    return round(seasonal_kw + delta_units * sec_kwh_per_unit, 3)


def detect_forecast_peak_risk(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    history = [float(v) for v in payload.get("history_kw", []) if isinstance(v, (int, float))]
    limit_kw = payload.get("threshold_kw")
    quality = str(payload.get("quality", "good")).casefold()
    synthetic = bool(payload.get("synthetic", False))
    if not isinstance(limit_kw, (int, float)) or quality not in {"good", "fresh"}:
        return ()

    forecast_kw = payload.get("forecast_kw")
    if not isinstance(forecast_kw, (int, float)) and history:
        forecast_kw = seasonal_schedule_forecast_kw(
            hourly_baseline_kw=history,
            scheduled_output_units_per_hour=float(payload.get("scheduled_uph", 0.0) or 0.0),
            baseline_units_per_hour=float(payload.get("baseline_uph", 0.0) or 0.0),
            sec_kwh_per_unit=float(payload.get("sec_kwh_per_unit", 0.0) or 0.0),
        )
    if isinstance(forecast_kw, (int, float)) and forecast_kw > limit_kw:
        slope = linear_slope(history) if history else None
        return (
            DetectionCandidate(
                "energy_peak_forecast",
                "energy",
                "ENERGY_PEAK_RISK",
                plant_id,
                now_utc,
                {
                    "forecast_kw": float(forecast_kw),
                    "threshold_kw": float(limit_kw),
                    "trend_slope": slope,
                    "method": "seasonal_baseline_plus_schedule_regression",
                },
                quality,
                synthetic,
            ),
        )
    return detect_energy_peak(plant_id=plant_id, payload=payload, now_utc=now_utc)


def detect_standby_waste(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    quality = str(payload.get("quality", "unknown")).casefold()
    if quality not in {"good", "fresh"}:
        return ()
    is_idle = bool(payload.get("line_idle", False))
    measured_kw = payload.get("measured_kw")
    baseline_standby_kw = payload.get("baseline_standby_kw")
    if (
        not is_idle
        or not isinstance(measured_kw, (int, float))
        or not isinstance(baseline_standby_kw, (int, float))
        or measured_kw <= baseline_standby_kw
    ):
        return ()
    excess_kw = round(float(measured_kw) - float(baseline_standby_kw), 3)
    return (
        DetectionCandidate(
            "standby_energy_waste",
            "energy",
            "STANDBY_WASTE_DETECTED",
            plant_id,
            now_utc,
            {
                "measured_kw": float(measured_kw),
                "baseline_standby_kw": float(baseline_standby_kw),
                "excess_kw": excess_kw,
                "line_id": payload.get("line_id"),
            },
            quality,
            bool(payload.get("synthetic", False)),
        ),
    )


def detect_compressed_air_leak(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    quality = str(payload.get("quality", "unknown")).casefold()
    if quality not in {"good", "fresh"}:
        return ()
    no_load = bool(payload.get("no_load_window", True))
    flow = payload.get("flow_rate")
    baseline_flow = payload.get("baseline_no_load_flow")
    history = [float(v) for v in payload.get("history_flow", []) if isinstance(v, (int, float))]
    if (
        not no_load
        or not isinstance(flow, (int, float))
        or not isinstance(baseline_flow, (int, float))
        or flow <= baseline_flow
    ):
        return ()
    z = robust_z_score(history, float(flow)) if history else None
    slope = linear_slope(history) if history else None
    return (
        DetectionCandidate(
            "compressed_air_leak",
            "utilities",
            "COMPRESSED_AIR_LEAK",
            plant_id,
            now_utc,
            {
                "asset_id": payload.get("asset_id"),
                "flow_rate": float(flow),
                "baseline_no_load_flow": float(baseline_flow),
                "excess_flow": round(float(flow) - float(baseline_flow), 3),
                "robust_z": z,
                "trend_slope": slope,
            },
            quality,
            bool(payload.get("synthetic", False)),
        ),
    )


def detect_power_factor_violation(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    quality = str(payload.get("quality", "unknown")).casefold()
    pf = payload.get("power_factor")
    limit = payload.get("power_factor_limit")
    if (
        quality not in {"good", "fresh"}
        or not isinstance(pf, (int, float))
        or not isinstance(limit, (int, float))
        or pf >= limit
    ):
        return ()
    return (
        DetectionCandidate(
            "power_factor_violation",
            "energy",
            "POWER_FACTOR_VIOLATION",
            plant_id,
            now_utc,
            {"power_factor": float(pf), "power_factor_limit": float(limit), "asset_id": payload.get("asset_id")},
            quality,
            bool(payload.get("synthetic", False)),
        ),
    )


def detect_equipment_anomaly(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    quality = str(payload.get("quality", "unknown")).casefold()
    value = payload.get("value")
    history = [float(v) for v in payload.get("history", []) if isinstance(v, (int, float))]
    z_threshold = float(payload.get("z_threshold", 3.0) or 3.0)
    hi_limit = payload.get("hi_limit")
    lo_limit = payload.get("lo_limit")
    if quality not in {"good", "fresh"} or not isinstance(value, (int, float)):
        return ()
    val = float(value)
    z = robust_z_score(history, val) if history else None
    slope = linear_slope(history) if history else None
    breached_band = (
        (isinstance(hi_limit, (int, float)) and val > float(hi_limit))
        or (isinstance(lo_limit, (int, float)) and val < float(lo_limit))
        or (z is not None and abs(z) >= z_threshold)
    )
    if not breached_band:
        return ()
    return (
        DetectionCandidate(
            "equipment_anomaly",
            "utilities",
            "EQUIPMENT_ANOMALY",
            plant_id,
            now_utc,
            {"asset_id": payload.get("asset_id"), "value": val, "robust_z": z, "trend_slope": slope},
            quality,
            bool(payload.get("synthetic", False)),
        ),
    )


def detect_future_coverage_gap(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    horizon_hours = int(payload.get("horizon_hours", 72) or 72)
    slots = payload.get("shift_slots")
    if not isinstance(slots, list):
        return ()
    gaps: list[dict[str, Any]] = []
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        req = int(slot.get("required_count", 0) or 0)
        avail = int(slot.get("available_certified_count", 0) or 0)
        if avail < req:
            gaps.append({
                "shift_id": slot.get("shift_id"),
                "line_id": slot.get("line_id"),
                "skill": slot.get("skill"),
                "required": req,
                "available": avail,
                "deficit": req - avail,
            })
    if not gaps:
        return ()
    return (
        DetectionCandidate(
            "future_coverage_gap",
            "workforce",
            "WORKFORCE_COVERAGE_GAP",
            plant_id,
            now_utc,
            {"horizon_hours": horizon_hours, "gaps": gaps[:20]},
            str(payload.get("quality", "good")).casefold(),
            bool(payload.get("synthetic", False)),
        ),
    )


def detect_permit_expiry(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    remaining_s = payload.get("remaining_seconds")
    lead_s = payload.get("warning_lead_seconds")
    if (
        not isinstance(remaining_s, (int, float))
        or not isinstance(lead_s, (int, float))
        or remaining_s > lead_s
    ):
        return ()
    return (
        DetectionCandidate(
            "permit_expiry",
            "ehs",
            "EHS_PERMIT_EXPIRING",
            plant_id,
            now_utc,
            {"permit_id": payload.get("permit_id"), "remaining_seconds": float(remaining_s)},
            "good",
            bool(payload.get("synthetic", False)),
        ),
    )


def detect_certification_expiry(
    *, plant_id: str, payload: dict[str, Any], now_utc: datetime
) -> tuple[DetectionCandidate, ...]:
    remaining_days = payload.get("remaining_days")
    lead_days = payload.get("warning_lead_days")
    if (
        not isinstance(remaining_days, (int, float))
        or not isinstance(lead_days, (int, float))
        or remaining_days > lead_days
    ):
        return ()
    return (
        DetectionCandidate(
            "certification_expiry",
            "workforce",
            "WORKFORCE_CERT_EXPIRING",
            plant_id,
            now_utc,
            {
                "employee_id": payload.get("employee_id"),
                "skill": payload.get("skill"),
                "remaining_days": float(remaining_days),
            },
            "good",
            bool(payload.get("synthetic", False)),
        ),
    )


class _FnDetector:
    def __init__(self, code: str, fn: Any) -> None:
        self.code = code
        self._fn = fn

    def detect(self, *, plant_id: str, payload: dict[str, Any], now_utc: datetime) -> tuple[DetectionCandidate, ...]:
        return self._fn(plant_id=plant_id, payload=payload, now_utc=now_utc)


def register_builtin_detectors() -> tuple[str, ...]:
    entries: list[tuple[str, Any]] = [
        ("energy.peak_risk", detect_forecast_peak_risk),
        ("energy.waste", detect_standby_waste),
        ("energy.power_factor", detect_power_factor_violation),
        ("utilities.anomaly", detect_equipment_anomaly),
        ("utilities.leak", detect_compressed_air_leak),
        ("ehs.permit_expiring", detect_permit_expiry),
        ("workforce.cert_expiring", detect_certification_expiry),
        ("workforce.coverage_gap", detect_future_coverage_gap),
        ("data.degraded", detect_data_quality),
    ]
    existing = set(detector_registry.codes())
    for code, fn in entries:
        if code not in existing:
            detector: Detector = _FnDetector(code, fn)
            detector_registry.register(detector)
    return detector_registry.codes()


register_builtin_detectors()
