"""Utilities & equipment condition intelligence: asset-class templates, health index, heuristic trend, CMMS enrichment."""
from __future__ import annotations

import uuid
from datetime import datetime
from statistics import median
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.detection.forecasting import linear_slope
from app.detection.statistical import robust_z_score
from app.models import EquipmentConditionRecord, TagMapping, TelemetryReading, UtilityAsset
from app.services.config_service import get_plant

ASSET_CLASS_TEMPLATES: dict[str, dict[str, Any]] = {
    "compressor": {
        "default_parts": ["intake_filter_element", "shaft_seal_kit", "bearing_pack"],
        "estimated_duration_min": 90,
        "permit_prerequisites": ["LOTO_ISOLATION", "PRESSURE_VENT_CHECK"],
        "key_metrics": ["pressure", "vibration", "temperature"],
    },
    "chiller": {
        "default_parts": ["condenser_brush_kit", "strainer_gasket"],
        "estimated_duration_min": 120,
        "permit_prerequisites": ["LOTO_ISOLATION", "CONFINED_OR_CHEMICAL_CHECK"],
        "key_metrics": ["temperature", "flow", "kw_per_tr"],
    },
    "boiler": {
        "default_parts": ["safety_valve_gasket", "level_probe"],
        "estimated_duration_min": 150,
        "permit_prerequisites": ["LOTO_ISOLATION", "HOT_WORK_OR_THERMAL_PERMIT"],
        "key_metrics": ["steam_pressure", "temperature", "flow"],
    },
    "generator": {
        "default_parts": ["fuel_filter", "avr_harness_check"],
        "estimated_duration_min": 90,
        "permit_prerequisites": ["LOTO_ISOLATION", "ELECTRICAL_ARC_CHECK"],
        "key_metrics": ["current", "temperature", "power_factor"],
    },
    "pump": {
        "default_parts": ["mechanical_seal", "impeller_wear_ring"],
        "estimated_duration_min": 75,
        "permit_prerequisites": ["LOTO_ISOLATION"],
        "key_metrics": ["flow", "vibration", "current"],
    },
    "motor": {
        "default_parts": ["de_nde_bearing", "insulation_varnish"],
        "estimated_duration_min": 60,
        "permit_prerequisites": ["LOTO_ISOLATION", "ELECTRICAL_ISOLATION"],
        "key_metrics": ["current", "vibration", "temperature"],
    },
}


def normalize_asset_class(asset_type: str) -> str:
    lower = asset_type.strip().lower()
    for key in ASSET_CLASS_TEMPLATES:
        if key in lower:
            return key
    return "compressor" if "air" in lower else "motor"


def compute_asset_condition(
    db: Session,
    *,
    plant_id: str,
    asset_id: str,
    now_utc: datetime | None = None,
) -> EquipmentConditionRecord:
    """Compute statistical health index and explicitly heuristic time-to-threshold (calibrated_rul=False)."""
    plant = get_plant(db, plant_id)
    asset = db.scalar(select(UtilityAsset).where(UtilityAsset.plant_id == plant_id, UtilityAsset.id == asset_id))
    if asset is None:
        raise ValueError(f"Utility asset '{asset_id}' not found in plant '{plant_id}'.")

    now = ensure_utc(now_utc or utcnow())
    asset_class = normalize_asset_class(asset.asset_type)
    sensors = db.scalars(
        select(TagMapping).where(TagMapping.plant_id == plant_id, TagMapping.asset_id == asset_id)
    ).all()

    penalties: list[float] = []
    features: dict[str, Any] = {}
    slopes: list[float] = []
    heuristic_ttt: float | None = None
    low_band: float | None = None
    high_band: float | None = None
    evidence_ids: list[str] = []

    for sensor in sensors:
        readings = db.scalars(
            select(TelemetryReading)
            .where(
                TelemetryReading.plant_id == plant_id,
                TelemetryReading.sensor_id == sensor.id,
                TelemetryReading.quality_flag == "good",
                TelemetryReading.value.is_not(None),
                TelemetryReading.ts_utc <= now,
                TelemetryReading.is_synthetic.is_(plant.is_synthetic),
            )
            .order_by(desc(TelemetryReading.ts_utc))
            .limit(48)
        ).all()
        if not readings:
            continue
        vals = [float(r.value) for r in reversed(readings) if r.value is not None]
        if not vals:
            continue
        latest = vals[-1]
        z = robust_z_score(vals[:-1], latest) if len(vals) >= 4 else 0.0
        slope = linear_slope(vals)
        if slope is not None:
            slopes.append(slope)
        med = median(vals)
        penalty = min(40.0, abs(z or 0.0) * 6.0)
        if sensor.hi_limit is not None and latest > sensor.hi_limit:
            penalty = max(penalty, 35.0)
        if sensor.lo_limit is not None and latest < sensor.lo_limit:
            penalty = max(penalty, 35.0)
        penalties.append(penalty)
        features[sensor.id] = {
            "metric": sensor.metric_key,
            "latest": round(latest, 4),
            "median": round(med, 4),
            "robust_z": z,
            "slope_per_sample": slope,
        }
        evidence_ids.append(f"RD-{readings[0].id}")

        # Heuristic time-to-threshold ONLY when slope approaches hi/lo bound cleanly
        if heuristic_ttt is None and slope is not None and abs(slope) > 1e-4:
            if sensor.hi_limit is not None and slope > 0 and sensor.hi_limit > latest:
                hrs = (sensor.hi_limit - latest) / slope * 0.25
                heuristic_ttt = round(max(0.5, hrs), 2)
                low_band = round(heuristic_ttt * 0.65, 2)
                high_band = round(heuristic_ttt * 1.45, 2)
            elif sensor.lo_limit is not None and slope < 0 and latest > sensor.lo_limit:
                hrs = (latest - sensor.lo_limit) / abs(slope) * 0.25
                heuristic_ttt = round(max(0.5, hrs), 2)
                low_band = round(heuristic_ttt * 0.65, 2)
                high_band = round(heuristic_ttt * 1.45, 2)

    health_index = round(max(0.0, min(100.0, 100.0 - (sum(penalties) / max(1, len(penalties))))), 2)
    rec = EquipmentConditionRecord(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        asset_id=asset_id,
        asset_class=asset_class,
        health_index=health_index,
        method="heuristic_rolling_slope_not_calibrated_rul",
        features=features,
        trend_slope=round(sum(slopes) / len(slopes), 6) if slopes else None,
        heuristic_hours_to_threshold=heuristic_ttt,
        uncertainty_low_hours=low_band,
        uncertainty_high_hours=high_band,
        calibrated_rul=False,
        evidence_ids=evidence_ids[:20],
        is_synthetic=plant.is_synthetic,
        updated_at_utc=now,
    )
    db.add(rec)
    db.flush()
    return rec


def enrich_cmms_draft_payload(
    *,
    asset_id: str,
    asset_type: str,
    required_skill: str,
    evidence_ids: list[str],
    recommended_window: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build enriched advisory CMMS work-request payload (never executes equipment control)."""
    asset_class = normalize_asset_class(asset_type)
    tmpl = ASSET_CLASS_TEMPLATES.get(asset_class, ASSET_CLASS_TEMPLATES["motor"])
    return {
        "asset_id": asset_id,
        "asset_class": asset_class,
        "suggested_parts": list(tmpl["default_parts"]),
        "estimated_duration_min": int(tmpl["estimated_duration_min"]),
        "required_skills": [required_skill],
        "permit_prerequisites": list(tmpl["permit_prerequisites"]),
        "evidence_ids": list(evidence_ids),
        "recommended_maintenance_window": recommended_window,
        "calibrated_rul": False,
        "advisory_only": True,
    }
