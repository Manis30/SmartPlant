from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.security import ActorContext, resolve_actor, resolve_plant_id
from app.core.time_utils import to_plant_local_iso
from app.db.session import get_db
from app.models import Plant, SimulationRun
from app.schemas.api import LiveStreamRequest, ReplayStartRequest
from app.services.replay_service import (
    SCENARIO_CATALOG,
    pause_replay,
    reset_replay,
    resume_replay,
    set_live_stream,
    start_replay,
    step_replay,
)

router = APIRouter()


@router.get("/replay/scenarios")
def list_scenarios() -> list[dict[str, Any]]:
    return SCENARIO_CATALOG


@router.get("/replay/state")
def get_replay_state(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    sim = db.get(SimulationRun, f"SIM-{plant_id}") or db.get(SimulationRun, "SIM-CURRENT")
    plant = db.get(Plant, plant_id)
    tz = plant.timezone if plant else "Asia/Kolkata"
    if not sim:
        raise HTTPException(status_code=404, detail="Simulation state not found")
    return {
        "plant_id": plant_id,
        "scenario_key": sim.scenario_key,
        "status": sim.status,
        "step_index": sim.step_index,
        "live_stream_active": sim.live_stream_active,
        "tick_interval_s": sim.tick_interval_s,
        "sim_time_utc": sim.sim_time_utc.isoformat(),
        "sim_time_local": to_plant_local_iso(sim.sim_time_utc, tz),
        "log_entries": sim.log_entries,
    }


@router.post("/replay/start")
def replay_start(
    body: ReplayStartRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    try:
        return start_replay(
            db,
            scenario_key=body.scenario_key,
            auto_complete=body.auto_complete,
            actor=actor,
            plant_id=plant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/replay/step")
def replay_step(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    return step_replay(db, actor=actor, plant_id=plant_id)


@router.post("/replay/pause")
def replay_pause(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    sim = pause_replay(db, plant_id=plant_id)
    return {"plant_id": plant_id, "status": sim.status, "step_index": sim.step_index}


@router.post("/replay/resume")
def replay_resume(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    sim = resume_replay(db, plant_id=plant_id)
    return {"plant_id": plant_id, "status": sim.status, "step_index": sim.step_index}


@router.post("/replay/reset")
def replay_reset(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    sim = reset_replay(db, plant_id=plant_id)
    return {
        "plant_id": plant_id,
        "status": sim.status,
        "scenario_key": sim.scenario_key,
        "step_index": sim.step_index,
        "live_stream_active": sim.live_stream_active,
    }


@router.post("/replay/live")
def replay_toggle_live(
    body: LiveStreamRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    sim = set_live_stream(db, plant_id=plant_id, active=body.active)
    return {
        "plant_id": plant_id,
        "live_stream_active": sim.live_stream_active,
        "tick_interval_s": sim.tick_interval_s,
        "status": sim.status,
    }
