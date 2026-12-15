from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models import (
    Employee,
    MaintenanceHistorySeed,
    ProductionLine,
    ProductionOrder,
    TelemetryReading,
)


class SyntheticHistorianAdapter:
    """Mock read-only historian adapter backed by synthetic PostgreSQL telemetry."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def fetch_latest_readings(self, plant_id: str, sensor_ids: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sid in sensor_ids:
            r = self.db.scalar(
                select(TelemetryReading)
                .where(TelemetryReading.plant_id == plant_id, TelemetryReading.sensor_id == sid)
                .order_by(desc(TelemetryReading.ts_utc), desc(TelemetryReading.id))
                .limit(1)
            )
            if r:
                out.append(
                    {
                        "sensor_id": r.sensor_id,
                        "asset_id": r.asset_id,
                        "ts_utc": r.ts_utc.isoformat(),
                        "value": r.value,
                        "unit": r.unit,
                        "quality_flag": r.quality_flag,
                        "is_synthetic": True,
                    }
                )
        return out


class SyntheticMesAdapter:
    """Mock MES adapter backed by synthetic PostgreSQL lines and production orders."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_line_production_context(self, plant_id: str, line_ids: list[str], at_utc: datetime) -> dict[str, Any]:
        lines = self.db.scalars(
            select(ProductionLine).where(ProductionLine.plant_id == plant_id, ProductionLine.id.in_(line_ids))
        ).all()
        orders = self.db.scalars(
            select(ProductionOrder).where(ProductionOrder.plant_id == plant_id, ProductionOrder.line_id.in_(line_ids))
        ).all()
        return {
            "plant_id": plant_id,
            "at_utc": at_utc.isoformat(),
            "lines": [{"id": line.id, "status": line.status, "rated_uph": line.rated_uph} for line in lines],
            "orders": [{"id": o.id, "order_code": o.order_code, "urgency_tier": o.urgency_tier} for o in orders],
            "is_synthetic": True,
        }


class SyntheticCmmsAdapter:
    """Mock CMMS adapter backed by synthetic PostgreSQL maintenance history."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def list_asset_history(self, plant_id: str, asset_id: str) -> list[dict[str, Any]]:
        rows = self.db.scalars(
            select(MaintenanceHistorySeed)
            .where(MaintenanceHistorySeed.plant_id == plant_id, MaintenanceHistorySeed.asset_id == asset_id)
            .order_by(MaintenanceHistorySeed.days_ago)
        ).all()
        return [
            {
                "id": r.id,
                "asset_id": r.asset_id,
                "fault_type": r.fault_type,
                "downtime_min": r.downtime_min,
                "cost": r.cost,
                "is_synthetic": True,
            }
            for r in rows
        ]

    def prepare_work_request(self, plant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"status": "prepared_synthetic", "plant_id": plant_id, "payload": payload, "external_cmms_synced": False}


class SyntheticWorkforceAdapter:
    """Mock HRMS roster adapter backed by synthetic PostgreSQL employees."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_shift_roster(self, plant_id: str, shift_id: str) -> list[dict[str, Any]]:
        emps = self.db.scalars(
            select(Employee).where(Employee.plant_id == plant_id, Employee.shift_id == shift_id)
        ).all()
        return [{"id": e.id, "role": e.role, "line_id": e.line_id, "ot_week_hours": e.ot_week_hours} for e in emps]


class SyntheticEhsAdapter:
    """Mock EHS intake adapter (human-reported incidents only, no live CCTV)."""

    def submit_report(self, plant_id: str, report: dict[str, Any]) -> dict[str, Any]:
        return {"status": "accepted_synthetic", "plant_id": plant_id, "live_cctv_claimed": False, **report}
