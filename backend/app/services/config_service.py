from __future__ import annotations

from typing import Any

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


def get_threshold_map(db: Session, plant_id: str = "PL-01") -> dict[str, RuleThreshold]:
    rows = db.scalars(select(RuleThreshold).where(RuleThreshold.plant_id == plant_id)).all()
    return {r.key: r for r in rows}


def get_num_config(tmap: dict[str, RuleThreshold], key: str, default: float) -> float:
    row = tmap.get(key)
    if row is not None and row.value_num is not None:
        return float(row.value_num)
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


def next_prefixed_code(db: Session, column: Any, prefix: str, start: int) -> str:
    """Return a monotonically increasing unique code '<prefix><max+1>' safe across per-plant resets."""
    # Identifiers such as case_code are globally unique. Request sessions are
    # plant-scoped, so this narrow internal scan must see all allocated codes.
    # A transaction lock prevents simultaneous plants selecting the same ID.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:code_lock, 0))"),
            {"code_lock": f"smartplant:global_code:{prefix}"},
        )
    codes = db.scalars(select(column).execution_options(allow_global_code_scan=True)).all()
    max_num = start - 1
    plen = len(prefix)
    for code in codes:
        if isinstance(code, str) and code.startswith(prefix):
            try:
                num = int(code[plen:])
                if num > max_num:
                    max_num = num
            except ValueError:
                continue
    return f"{prefix}{max_num + 1}"
