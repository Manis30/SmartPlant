from __future__ import annotations

import math

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import AssetDependency, MeterBoundary, Plant, PlantActionPolicy, RuleThreshold, TariffSchedule


def get_plant(db: Session, plant_id: str = "PL-01") -> Plant:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise ValueError(f"Plant '{plant_id}' not found")
    return plant


def get_action_policy(db: Session, plant_id: str, action_kind: str) -> PlantActionPolicy | None:
    return db.scalar(
        select(PlantActionPolicy).where(
            PlantActionPolicy.plant_id == plant_id,
            PlantActionPolicy.action_kind == action_kind,
            PlantActionPolicy.is_current.is_(True),
        )
    )


class MissingPlantConfiguration(RuntimeError):
    def __init__(self, plant_id: str, key: str):
        self.plant_id = plant_id
        self.key = key
        super().__init__(f"Plant '{plant_id}' requires valid configuration for '{key}'.")


RECOVERY_WEIGHT_KEYS = ("production_impact", "recovery_time", "energy_impact", "workforce_feasibility",
                        "cost", "confidence", "urgency")
PRIORITY_WEIGHT_KEYS = ("safety", "production_impact", "order_urgency", "downtime", "cost", "confidence")
CONFIG_KEYS = {
    "correlation_window", "reopen_window", "sla_ownership_ack", "sla_supervisor_approval", "sla_manager_approval",
    "sla_execution", "max_plan_revisions", "max_verification_retries",
    "alarm_persistence", "utilities_stable_period", "min_mv_samples", "min_detectable_savings_kwh",
    "critical_air_pressure", "critical_temp_factor", "critical_vibration", "critical_flow_factor",
    "critical_steam_high", "critical_steam_low", "critical_current_factor",
    "max_overtime_per_week", "overtime_shift_length", "workforce_rest_hours", "min_operators_per_line",
    "min_line_coverage_pct", "vendor_buffer_min_slots", "workforce_max_future_skew_s",
    "workforce_roster_max_age_seconds", "workforce_overtime_multiplier",
    *(f"workforce_score_{name}" for name in ("skill", "on_shift", "call_in", "same_line", "overtime_penalty")),
    "recovery_rank_max_evidence_age_seconds", "recovery_rank_max_recovery_minutes",
    "recovery_rank_reference_production_impact", "recovery_rank_reference_energy_impact",
    "recovery_rank_reference_cost",
    "downtime_attribution_lead_s",
    "recovery_min_output_factor", "recovery_min_rate_fraction", "run_state_min_value", "avoidable_standby_fraction",
    "ingest_max_future_skew_s", "ingest_max_backfill_s", "ingest_max_backfill_utilities_s",
    "ingest_max_backfill_energy_s", "ingest_max_backfill_panel_s",
    "energy_detection_drift_pct",
    "agentic_runtime",
    "ehs_reinspection_max_age_seconds",
    "optimization_demand_limit_kw", "optimization_demand_rate_per_kw",
    "sentinel_permit_warning_seconds", "sentinel_certification_warning_days",
    "sentinel_telemetry_persistence_seconds",
    "recovery_hold_seconds", "recovery_max_observation_gap_seconds", "recovery_min_check_interval_seconds",
    *(f"recovery_rank_weight_{name}" for name in RECOVERY_WEIGHT_KEYS),
}


def valid_numeric_config(key: str, value: float | None) -> bool:
    if value is None or not math.isfinite(value) or value < 0:
        return False
    if key.startswith("recovery_rank_weight_"):
        return value <= 1
    if key.startswith("workforce_score_"):
        return value <= 100
    if key == "workforce_roster_max_age_seconds":
        return 0 < value <= 86400
    if key == "downtime_attribution_lead_s":
        return 0 < value <= 86400
    if key in {"recovery_min_output_factor", "recovery_min_rate_fraction"}:
        return 0 < value <= 1.5
    if key == "avoidable_standby_fraction":
        return 0 < value <= 1
    if key.startswith("ingest_max_"):
        return 0 <= value <= 172800
    if key == "energy_detection_drift_pct":
        return 0 < value <= 100
    if key == "agentic_runtime":
        return value in {0, 1}
    if key == "ehs_reinspection_max_age_seconds":
        return 0 < value <= 86400
    if key == "optimization_demand_limit_kw":
        return 0 < value <= 30_000
    if key == "optimization_demand_rate_per_kw":
        return value <= 1_000
    if key == "sentinel_permit_warning_seconds":
        return float(value).is_integer() and value <= 604800
    if key == "sentinel_certification_warning_days":
        return float(value).is_integer() and value <= 90
    if key == "sentinel_telemetry_persistence_seconds":
        return float(value).is_integer() and 1 <= value <= 3600
    if key in {"recovery_hold_seconds", "recovery_max_observation_gap_seconds", "recovery_min_check_interval_seconds"}:
        return float(value).is_integer() and 0 < value <= 86400
    if key == "min_line_coverage_pct":
        return value <= 100
    if key in {"max_overtime_per_week", "max_plan_revisions", "max_verification_retries",
               "vendor_buffer_min_slots", "workforce_max_future_skew_s"}:
        return True
    return value > 0


class ThresholdMap(dict[str, RuleThreshold]):
    def __init__(self, plant: Plant, rows):
        super().__init__((row.key, row) for row in rows)
        self.plant_id = plant.id
        self.is_synthetic = plant.is_synthetic


def get_threshold_map(db: Session, plant_id: str = "PL-01") -> ThresholdMap:
    rows = db.scalars(select(RuleThreshold).where(RuleThreshold.plant_id == plant_id)).all()
    return ThresholdMap(get_plant(db, plant_id), rows)


def get_num_config(tmap: dict[str, RuleThreshold], key: str, default: float) -> float:
    row = tmap.get(key)
    live = isinstance(tmap, ThresholdMap) and not tmap.is_synthetic
    if row is not None and row.value_num is not None and (not live or valid_numeric_config(key, row.value_num)):
        return float(row.value_num)
    if isinstance(tmap, ThresholdMap) and not tmap.is_synthetic:
        raise MissingPlantConfiguration(tmap.plant_id, key)
    return default


def get_str_config(tmap: dict[str, RuleThreshold], key: str, default: str) -> str:
    row = tmap.get(key)
    if row is not None and row.value_text is not None:
        return row.value_text
    return default


def get_downstream_impact_map(db: Session, asset_id: str, plant_id: str = "PL-01") -> dict[str, list[str]]:
    """Traverse configurable AssetDependency graph to find affected downstream assets and lines."""
    deps = db.scalars(select(AssetDependency).where(AssetDependency.plant_id == plant_id)).all()
    by_up: dict[str, list[AssetDependency]] = {}
    for d in deps:
        by_up.setdefault(d.upstream_asset_id, []).append(d)

    seen_assets: set[str] = {asset_id}
    lines: list[str] = []
    downstream_assets: list[str] = []
    queue = [asset_id]
    while queue:
        cur = queue.pop(0)
        for edge in by_up.get(cur, []):
            if edge.downstream_line_id and edge.downstream_line_id not in lines:
                lines.append(edge.downstream_line_id)
            if edge.downstream_asset_id and edge.downstream_asset_id not in seen_assets:
                seen_assets.add(edge.downstream_asset_id)
                downstream_assets.append(edge.downstream_asset_id)
                queue.append(edge.downstream_asset_id)

    return {"lines": lines, "assets": downstream_assets}


def current_tariff_rate(db: Session, hour_local: int, plant_id: str = "PL-01") -> tuple[str, float]:
    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant_id)).all()
    for t in tariffs:
        if t.from_hour > t.to_hour:
            if hour_local >= t.from_hour or hour_local < t.to_hour:
                return t.name, float(t.rate_per_kwh)
        else:
            if t.from_hour <= hour_local < t.to_hour:
                return t.name, float(t.rate_per_kwh)
    if not get_plant(db, plant_id).is_synthetic:
        raise MissingPlantConfiguration(plant_id, "tariff_schedule")
    return "Normal", 7.9


def get_meter_boundary(
    db: Session,
    plant_id: str = "PL-01",
    asset_id: str | None = None,
    line_id: str | None = None,
) -> MeterBoundary | None:
    if line_id:
        mb = db.scalar(
            select(MeterBoundary).where(
                MeterBoundary.plant_id == plant_id,
                MeterBoundary.line_id == line_id,
            )
        )
        if mb:
            return mb
    if asset_id:
        return db.scalar(
            select(MeterBoundary).where(
                MeterBoundary.plant_id == plant_id,
                MeterBoundary.asset_id == asset_id,
            )
        )
    return None


_CODE_SEQUENCES = {
    "CS-": "seq_case_code",
    "ACT-": "seq_action_code",
    "EVD-": "seq_evidence_code",
    "EHS-": "seq_ehs_code",
    "MV-": "seq_mv_code",
    "HO-": "seq_handover_code",
    "ALM-": "seq_alarm_id",
}


def next_prefixed_code(db: Session, prefix: str) -> str:
    sequence = _CODE_SEQUENCES[prefix]
    number = db.scalar(text("SELECT nextval(CAST(:seq AS regclass))"), {"seq": f"public.{sequence}"})
    return f"{prefix}{number}"
