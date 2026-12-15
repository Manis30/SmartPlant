from datetime import datetime, timedelta, timezone

from app.detection.telemetry import TelemetryRule, sustained_transition, telemetry_rule
from app.models import TagMapping, TelemetryReading

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def evaluate(values, *, active=False, quality="good", later=None):
    rule = TelemetryRule("power_factor_violation", "energy", 0.9, None, 0.04)
    readings = [
        TelemetryReading(ts_utc=NOW - timedelta(seconds=age), value=value, unit="ratio", quality_flag=quality)
        for age, value in values
    ]
    result = sustained_transition(
        readings, rule=rule, now=later or NOW, unit="ratio",
        active=active, stale_after_s=10, persistence_s=10,
    )
    return result[0] if result else None


def test_power_factor_requires_persistence_and_hysteresis():
    assert evaluate([(0, 0.85), (5, 0.87), (10, 0.83)]) == "opened"
    assert evaluate([(0, 0.96), (5, 0.95), (10, 0.945)], active=True) == "recovered"
    assert evaluate([(0, 0.93), (5, 0.92), (10, 0.92)], active=True) is None
    assert evaluate([(0, 0.85), (1, 0.86), (2, 0.87)]) is None


def test_bad_stale_future_or_gapped_readings_do_not_change_episode():
    values = [(0, 0.85), (5, 0.87), (10, 0.83)]
    assert evaluate(values, quality="missing") is None
    assert evaluate(values, later=NOW + timedelta(seconds=11)) is None
    assert evaluate([(-1, 0.85), (5, 0.87), (10, 0.83)]) is None
    assert evaluate([(0, 0.85), (0, 0.86), (10, 0.83)]) is None
    assert evaluate([(0, 0.85), (15, 0.86), (20, 0.83)]) is None


def test_peak_detection_requires_kw_mapping():
    tag = TagMapping(metric_key="load", unit="kWh", warn_hi=250, hysteresis=5)
    assert telemetry_rule(tag) is None
    tag.unit = "kW"
    assert telemetry_rule(tag) == TelemetryRule("energy_peak_risk", "energy", None, 250, 5)
