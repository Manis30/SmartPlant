from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.config import get_settings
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

def require_replay_demo(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
) -> None:
    settings = get_settings()
    if settings.app_env == "production" or not settings.demo_auth_enabled:
        raise HTTPException(status_code=404, detail="Replay is unavailable in this environment")
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        raise HTTPException(status_code=404, detail="Replay is available only for synthetic development plants")


router = APIRouter(dependencies=[Depends(require_replay_demo)])


@router.get("/replay/scenarios")
def list_scenarios() -> list[dict[str, Any]]:
    return SCENARIO_CATALOG


@router.get("/replay/state")
def get_replay_state(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    sim = db.get(SimulationRun, f"SIM-{plant_id}")
    if sim is None:
        candidate = db.get(SimulationRun, "SIM-CURRENT")
        if candidate and candidate.plant_id == plant_id:
            sim = candidate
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
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    if actor.role != "Plant Manager":
        raise HTTPException(status_code=403, detail="Plant Manager role required to reset replay state")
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
