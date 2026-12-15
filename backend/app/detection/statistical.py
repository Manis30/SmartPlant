from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

from app.detection.registry import DetectionCandidate


def robust_z_score(values: list[float], current: float) -> float | None:
    if len(values) < 3:
        return None
    center = median(values)
    deviations = [abs(item - center) for item in values]
    mad = median(deviations)
    if mad == 0:
        return 0.0 if current == center else None
    return round(0.6745 * (current - center) / mad, 4)


def detect_energy_peak(*, plant_id: str, payload: dict[str, Any], now_utc: datetime) -> tuple[DetectionCandidate, ...]:
    history = [float(value) for value in payload.get("history_kw", []) if isinstance(value, (int, float))]
    current = payload.get("current_kw")
    threshold = payload.get("threshold_kw")
    if not isinstance(current, (int, float)) or not isinstance(threshold, (int, float)) or current <= threshold:
        return ()
    score = robust_z_score(history, float(current))
    return (DetectionCandidate("energy_peak_risk", "energy", "ENERGY_PEAK_RISK", plant_id, now_utc, {"current_kw": current, "threshold_kw": threshold, "robust_z": score}, str(payload.get("quality", "unknown")), bool(payload.get("synthetic", False))),)


def detect_data_quality(*, plant_id: str, payload: dict[str, Any], now_utc: datetime) -> tuple[DetectionCandidate, ...]:
    quality = str(payload.get("quality", "unknown")).casefold()
    if quality in {"good", "fresh"}:
        return ()
    return (DetectionCandidate("data_quality_degradation", "platform", "DATA_QUALITY_DEGRADED", plant_id, now_utc, {"quality": quality, "source_id": payload.get("source_id")}, quality, bool(payload.get("synthetic", False))),)
