from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import Plant, SimulationRun


def plant_now_utc(db: Session, plant_id: str) -> datetime:
    """Use replay time only for a synthetic plant; live plants always use wall-clock UTC."""
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        return utcnow()

    simulation = db.get(SimulationRun, f"SIM-{plant_id}")
    if simulation is None:
        candidate = db.get(SimulationRun, "SIM-CURRENT")
        if candidate and candidate.plant_id == plant_id:
            simulation = candidate
    if simulation and simulation.plant_id == plant_id:
        return ensure_utc(simulation.sim_time_utc)
    return utcnow()
