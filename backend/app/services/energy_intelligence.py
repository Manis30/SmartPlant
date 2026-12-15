"""Live Energy intelligence: regression baselines, ToD/EU dynamic tariffs, demand/PF charges, Scope 2."""
from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import EnergyBaselineModel, TariffSchedule
from app.services.compliance_service import get_active_reviewed_rule
from app.services.config_service import get_plant


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve square dense linear system via partial-pivot Gaussian elimination."""
    n = len(b)
    mat = [list(row) + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(mat[r][col]))
        if abs(mat[pivot][col]) < 1e-10:
            return None
        mat[col], mat[pivot] = mat[pivot], mat[col]
        diag = mat[col][col]
        for j in range(col, n + 1):
            mat[col][j] /= diag
        for r in range(n):
            if r == col:
                continue
            factor = mat[r][col]
            for j in range(col, n + 1):
                mat[r][j] -= factor * mat[col][j]
    return [mat[i][n] for i in range(n)]


def fit_energy_baseline_model(
    db: Session,
    *,
    plant_id: str,
    line_id: str | None,
    asset_id: str | None,
    samples: list[dict[str, float]],
    drivers: tuple[str, ...] = ("production_units", "operating_hours"),
    min_r_squared: float = 0.55,
    max_cv_rmse_pct: float = 35.0,
    valid_from_utc: datetime | None = None,
    valid_to_utc: datetime | None = None,
) -> EnergyBaselineModel:
    """Fit and persist an OLS energy regression baseline with R^2 and CV-RMSE validity gates."""
    plant = get_plant(db, plant_id)
    now = utcnow()
    valid_from = ensure_utc(valid_from_utc or now)
    valid_to = ensure_utc(valid_to_utc) if valid_to_utc else None

    clean_samples = [
        s for s in samples
        if isinstance(s.get("energy_kwh"), (int, float))
        and math.isfinite(float(s["energy_kwh"]))
        and all(isinstance(s.get(d), (int, float)) and math.isfinite(float(s[d])) for d in drivers)
    ]
    n = len(clean_samples)
    model_id = str(uuid.uuid4())
    if n < max(6, len(drivers) + 3):
        rec = EnergyBaselineModel(
            id=model_id,
            plant_id=plant_id,
            asset_id=asset_id,
            line_id=line_id,
            drivers=list(drivers),
            coefficients={d: 0.0 for d in drivers},
            intercept=0.0,
            r_squared=0.0,
            rmse=0.0,
            cv_rmse_pct=None,
            sample_count=n,
            is_valid=False,
            rejection_reason=f"Insufficient valid regression samples ({n} < {max(6, len(drivers) + 3)} required).",
            valid_from_utc=valid_from,
            valid_to_utc=valid_to,
            is_synthetic=plant.is_synthetic,
            created_at_utc=now,
        )
        db.add(rec)
        db.flush()
        return rec

    ys = [float(s["energy_kwh"]) for s in clean_samples]
    xs = [[1.0, *(float(s[d]) for d in drivers)] for s in clean_samples]
    cols = len(xs[0])
    xtx = [[sum(xs[i][r] * xs[i][c] for i in range(n)) for c in range(cols)] for r in range(cols)]
    xty = [sum(xs[i][r] * ys[i] for i in range(n)) for r in range(cols)]
    beta = _solve_linear_system(xtx, xty)
    if beta is None:
        rec = EnergyBaselineModel(
            id=model_id,
            plant_id=plant_id,
            asset_id=asset_id,
            line_id=line_id,
            drivers=list(drivers),
            coefficients={d: 0.0 for d in drivers},
            intercept=0.0,
            r_squared=0.0,
            rmse=0.0,
            cv_rmse_pct=None,
            sample_count=n,
            is_valid=False,
            rejection_reason="Collinear or zero-variance drivers prevent OLS baseline fit.",
            valid_from_utc=valid_from,
            valid_to_utc=valid_to,
            is_synthetic=plant.is_synthetic,
            created_at_utc=now,
        )
        db.add(rec)
        db.flush()
        return rec

    intercept = float(beta[0])
    coeffs = {d: round(float(beta[idx + 1]), 6) for idx, d in enumerate(drivers)}
    preds = [sum(beta[j] * xs[i][j] for j in range(cols)) for i in range(n)]
    y_mean = sum(ys) / n
    sse = sum((y - yhat) ** 2 for y, yhat in zip(ys, preds, strict=True))
    sst = sum((y - y_mean) ** 2 for y in ys)
    r2 = 1.0 - (sse / sst) if sst > 1e-9 else 0.0
    rmse = math.sqrt(sse / n)
    cv_rmse_pct = (rmse / y_mean * 100.0) if y_mean > 1e-9 else None

    rejection_reasons: list[str] = []
    if r2 < min_r_squared:
        rejection_reasons.append(f"R^2 {r2:.3f} < required {min_r_squared:.2f}")
    if cv_rmse_pct is None or cv_rmse_pct > max_cv_rmse_pct:
        rejection_reasons.append(f"CV-RMSE {cv_rmse_pct if cv_rmse_pct is not None else 'N/A'}% > {max_cv_rmse_pct:.1f}%")

    rec = EnergyBaselineModel(
        id=model_id,
        plant_id=plant_id,
        asset_id=asset_id,
        line_id=line_id,
        drivers=list(drivers),
        coefficients=coeffs,
        intercept=round(intercept, 6),
        r_squared=round(r2, 4),
        rmse=round(rmse, 4),
        cv_rmse_pct=round(cv_rmse_pct, 2) if cv_rmse_pct is not None else None,
        sample_count=n,
        is_valid=not rejection_reasons,
        rejection_reason="; ".join(rejection_reasons) if rejection_reasons else None,
        valid_from_utc=valid_from,
        valid_to_utc=valid_to,
        is_synthetic=plant.is_synthetic,
        created_at_utc=now,
    )
    db.add(rec)
    db.flush()
    return rec


def get_valid_energy_baseline(
    db: Session,
    *,
    plant_id: str,
    line_id: str | None = None,
    asset_id: str | None = None,
    is_synthetic: bool = False,
) -> EnergyBaselineModel | None:
    filters = [
        EnergyBaselineModel.plant_id == plant_id,
        EnergyBaselineModel.is_valid.is_(True),
        EnergyBaselineModel.is_synthetic.is_(is_synthetic),
    ]
    if line_id:
        filters.append(EnergyBaselineModel.line_id == line_id)
    if asset_id:
        filters.append(EnergyBaselineModel.asset_id == asset_id)
    return db.scalar(select(EnergyBaselineModel).where(*filters).order_by(desc(EnergyBaselineModel.created_at_utc)).limit(1))


def predict_baseline_kwh(model: EnergyBaselineModel, *, driver_values: dict[str, float]) -> float:
    val = float(model.intercept)
    for driver, coef in (model.coefficients or {}).items():
        val += float(coef) * float(driver_values.get(driver, 0.0))
    return max(0.0, round(val, 4))


def compute_tariff_cost(
    db: Session,
    *,
    plant_id: str,
    hourly_kwh: dict[int, float],
    peak_kva: float = 0.0,
    prior_peak_kva: float = 0.0,
    demand_charge_per_kva: float | None = None,
    power_factor: float | None = None,
    pf_target: float | None = None,
    pf_penalty_pct_per_0_01: float = 0.0,
) -> dict[str, Any]:
    """Compute energy + demand + PF charges strictly from configured plant tariffs."""
    plant = get_plant(db, plant_id)
    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant_id)).all()
    if not tariffs:
        return {"supported": False, "reason": "plant_tariff_schedule_missing"}

    energy_cost = 0.0
    total_kwh = 0.0
    bands_used: list[str] = []
    for hr, kwh in hourly_kwh.items():
        matched = [
            t for t in tariffs
            if ((t.from_hour <= hr < t.to_hour) if t.from_hour < t.to_hour else (hr >= t.from_hour or hr < t.to_hour))
        ]
        if len(matched) != 1:
            return {"supported": False, "reason": f"tariff_ambiguous_or_missing_for_hour_{hr}"}
        rate = float(matched[0].rate_per_kwh)
        energy_cost += float(kwh) * rate
        total_kwh += float(kwh)
        bands_used.append(matched[0].name)

    inc_kva = max(0.0, float(peak_kva) - float(prior_peak_kva))
    demand_cost = inc_kva * float(demand_charge_per_kva) if demand_charge_per_kva is not None else 0.0
    pf_adjustment = 0.0
    if power_factor is not None and pf_target is not None and power_factor < pf_target and pf_penalty_pct_per_0_01 > 0:
        steps = (pf_target - power_factor) / 0.01
        pf_adjustment = energy_cost * (steps * pf_penalty_pct_per_0_01 / 100.0)

    return {
        "supported": True,
        "currency_code": plant.currency_code,
        "total_kwh": round(total_kwh, 3),
        "energy_cost": round(energy_cost, 2),
        "demand_cost": round(demand_cost, 2),
        "pf_adjustment_cost": round(pf_adjustment, 2),
        "total_cost": round(energy_cost + demand_cost + pf_adjustment, 2),
        "bands_used": sorted(set(bands_used)),
        "is_synthetic": plant.is_synthetic,
    }


def calculate_scope2_emissions(
    db: Session,
    *,
    plant_id: str,
    kwh: float,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute Scope 2 CO2e only when a reviewed emissions_factor ComplianceRule with source_ref exists."""
    now = ensure_utc(now_utc or utcnow())
    rule, has_draft = get_active_reviewed_rule(db, plant_id=plant_id, category="emissions_factor", now_utc=now)
    ef_val = (rule.parameters or {}).get("kg_co2_per_kwh") if rule else None
    if rule is None or not isinstance(ef_val, (int, float)):
        return {
            "supported": False,
            "reason": "emissions_factor_draft_unreviewed" if has_draft else "emissions_factor_missing",
            "tco2e": None,
        }
    ef = float(ef_val)
    return {
        "supported": True,
        "kwh": round(float(kwh), 3),
        "kg_co2_per_kwh": ef,
        "tco2e": round(float(kwh) * ef / 1000.0, 4),
        "rule_code": rule.rule_code,
        "source_ref": rule.source_ref,
    }
