"""Deterministic SmartPlant detection layer."""

from app.detection.forecasting import (
    detect_certification_expiry,
    detect_compressed_air_leak,
    detect_equipment_anomaly,
    detect_forecast_peak_risk,
    detect_future_coverage_gap,
    detect_permit_expiry,
    detect_power_factor_violation,
    detect_standby_waste,
    register_builtin_detectors,
)
from app.detection.registry import DetectorRegistry, detector_registry

__all__ = [
    "DetectorRegistry",
    "detector_registry",
    "detect_certification_expiry",
    "detect_compressed_air_leak",
    "detect_equipment_anomaly",
    "detect_forecast_peak_risk",
    "detect_future_coverage_gap",
    "detect_permit_expiry",
    "detect_power_factor_violation",
    "detect_standby_waste",
    "register_builtin_detectors",
]
