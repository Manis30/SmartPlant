from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor
from app.core.time_utils import to_plant_local_iso
from app.db.session import get_db
from app.models import Plant, SimulationRun
from app.schemas.api import ReplayStartRequest
from app.services.replay_service import (
    SCENARIO_CATALOG,
    pause_replay,
    reset_replay,
    resume_replay,
    start_replay,
    step_replay,
)

router = APIRouter()


@router.get("/replay/scenarios")
def list_scenarios() -> list[dict[str, Any]]:
    return SCENARIO_CATALOG


@router.get("/replay/state")
def get_replay_state(db: Session = Depends(get_db)) -> dict[str, Any]:
    sim = db.get(SimulationRun, "SIM-CURRENT")
    plant = db.get(Plant, "PL-01")
    tz = plant.timezone if plant else "Asia/Kolkata"
    if not sim:
        raise HTTPException(status_code=404, detail="Simulation state not found")
    return {
        "scenario_key": sim.scenario_key,
        "status": sim.status,
        "step_index": sim.step_index,
        "sim_time_utc": sim.sim_time_utc.isoformat(),
        "sim_time_local": to_plant_local_iso(sim.sim_time_utc, tz),
        "log_entries": sim.log_entries,
    }


@router.post("/replay/start")
def replay_start(
    body: ReplayStartRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        return start_replay(
            db,
            scenario_key=body.scenario_key,
            auto_complete=body.auto_complete,
            actor=actor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/replay/step")
def replay_step(
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return step_replay(db, actor=actor)


@router.post("/replay/pause")
def replay_pause(db: Session = Depends(get_db)) -> dict[str, Any]:
    sim = pause_replay(db)
    return {"status": sim.status, "step_index": sim.step_index}


@router.post("/replay/resume")
def replay_resume(db: Session = Depends(get_db)) -> dict[str, Any]:
    sim = resume_replay(db)
    return {"status": sim.status, "step_index": sim.step_index}


@router.post("/replay/reset")
def replay_reset(db: Session = Depends(get_db)) -> dict[str, Any]:
    sim = reset_replay(db)
    return {"status": sim.status, "scenario_key": sim.scenario_key, "step_index": sim.step_index}
