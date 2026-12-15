from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    ApprovalRecord,
    EnergyBaselineMv,
    EnergyMvWindowEvidence,
    IncidentCase,
    MeterBoundary,
    Plant,
    ProductionLine,
    SimulationRun,
    TagMapping,
    TelemetryReading,
    WorkAction,
)
from app.seed.seeder import reset_runtime_state
from app.services.agent_observability import record_agent_run, record_failed_agent_run_isolated
from app.services.agents.energy_agent import create_pending_mv_record, evaluate_energy_mv
from app.services.config_service import get_downstream_impact_map
from app.schemas.api import ProductionContextEventRequest
from app.services.production_ingest import ingest_production_context_event
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    acknowledge_case,
    check_and_escalate_slas,
    decide_approval,
    generate_shift_handover,
    process_utility_sensor_event,
    record_work_action,
    run_recovery_verification,
)

SCENARIO_CATALOG = [
    {
        "key": "normal_operation",
        "name": "Normal Operation",
        "description": "All 4 domains evaluate nominal signals (NO path). Zero incidents created; data quality good.",
        "steps": [
            "Emit good-quality nominal readings across AC-01 and feeder meters",
            "Confirm zero alarms and zero incidents opened",
        ],
    },
    {
        "key": "compressor_full_recovery",
        "name": "Compressed-Air Disruption → Full Recovery",
        "description": "Primary E2E flow: AC-01 pressure drop -> dependency map -> order impact -> Energy boundary -> Workforce LOTO match -> ranked case -> approval -> repair -> split recovery -> M&V verified.",
        "steps": [
            "Inject 3s persistent pressure drop (4.6 bar) on AC-01 -> open ranked case",
            "Owner acknowledges, approves restricted LOTO isolation, and records repair",
            "Stabilize AC-01 (7.2 bar for 25s) & resume Line A/B/C -> verify & close operational case",
            "Collect comparable good meter window -> verify Energy M&V & prepare shift handover",
        ],
    },
    {
        "key": "duplicate_replayed_event",
        "name": "Duplicate / Replayed Event Suppression",
        "description": "Replays an identical AC-01 pressure event within the 300s dedupe window; idempotency suppresses duplicate and keeps one case.",
        "steps": [
            "Process AC-01 pressure breach with idempotency key 'ac01-r1-burst-1'",
            "Replay identical idempotency key within dedupe window -> suppressed_duplicate",
        ],
    },
    {
        "key": "stale_meter",
        "name": "Stale / Missing Meter & Telemetry Quality Gate",
        "description": "Marks AC-01 pressure and Line A meter readings stale; prevents false alarms, blocks recovery claims, and rejects M&V savings.",
        "steps": [
            "Open AC-01 incident & complete repair",
            "Inject stale telemetry & stale meter readings -> verify recovery & M&V both blocked",
        ],
    },
    {
        "key": "missed_ack_escalation",
        "name": "Missed Owner Acknowledgement & Escalation",
        "description": "Owner fails to acknowledge within 300s SLA; simulator advances clock and auto-escalates case to Plant Manager.",
        "steps": [
            "Open AC-01 incident with 300s ack SLA timer",
            "Advance simulated time +360s without ack -> SLA breached & escalated to Level 1",
        ],
    },
    {
        "key": "failed_repair_verification",
        "name": "Failed Repair Verification & Retry Escalation",
        "description": "Maintenance repair is marked complete while AC-01 pressure stays low (5.3 bar); verification fails, case stays open, and retry is issued.",
        "steps": [
            "Open AC-01 incident, approve, and complete repair",
            "Keep AC-01 pressure at 5.3 bar -> run verification -> Verification Failed & retry created",
        ],
    },
    {
        "key": "equipment_without_production_recovery",
        "name": "Equipment Recovers While Production Remains Stopped",
        "description": "AC-01 pressure stabilizes at 7.2 bar for 25s (Utilities PASS), but Line A/B remain stopped (Production FAIL); case stays open and routes next investigation.",
        "steps": [
            "Open AC-01 incident, approve, and complete repair",
            "Stabilize AC-01 pressure to 7.2 bar while keeping LN-A & LN-B stopped -> partial recovery routed",
        ],
    },
    {
        "key": "energy_mv_rejected_or_pending",
        "name": "Energy M&V Held Pending & Rejected (Boundary / Quality)",
        "description": "Operational case closes cleanly while Energy M&V remains Pending (insufficient window) and a second boundary-unsupported M&V is Rejected.",
        "steps": [
            "Close operational AC-01 case while leaving Energy M&V Pending (insufficient samples)",
            "Evaluate unmetered AC-02 boundary M&V -> Rejected without blocking operational close",
        ],
    },
]


def _approve_synthetic_pending_actions(
    db: Session,
    *,
    case_id: str,
    now_utc: datetime,
    plant_id: str,
    comment: str,
) -> None:
    """Simulate explicit human decisions for each pending action in a demo replay."""
    pending = db.scalars(
        select(ApprovalRecord)
        .where(ApprovalRecord.case_id == case_id, ApprovalRecord.status == "Pending")
        .order_by(ApprovalRecord.created_at_utc, ApprovalRecord.id)
    ).all()
    for approval in pending:
        decide_approval(
            db,
            case_id=case_id,
            approval_id=approval.id,
            decision="approve",
            comment=comment,
            actor=ActorContext("Plant Manager", "Synthetic Scenario Approver", plant_id),
            now_utc=now_utc,
            plant_id=plant_id,
        )


def _complete_synthetic_action(
    db: Session, *, action: WorkAction, plant_id: str, now_utc: datetime,
    note: str, evidence_desc: str | None = None,
) -> None:
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        raise ValueError("Replay execution requires a synthetic plant.")
    role = "Workforce Coordinator" if action.domain == "workforce" else "Production Line Supervisor"
    actor = ActorContext(role, f"Synthetic Scenario {role}", plant_id)
    for operation in ("start", "complete"):
        record_work_action(
            db, action_id=action.id, operation=operation, actor=actor, plant_id=plant_id,
            now_utc=now_utc, note=f"Synthetic replay: {note}",
            evidence_desc=f"Synthetic replay: {evidence_desc or note}",
        )


def _assigned_actions_in_dependency_order(db: Session, case_id: str) -> list[WorkAction]:
    actions = db.scalars(
        select(WorkAction)
        .where(WorkAction.case_id == case_id, WorkAction.status == "Assigned")
        .order_by(WorkAction.created_at_utc, WorkAction.id)
    ).all()
    remaining = {action.id: action for action in actions}
    completed = set(
        db.scalars(
            select(WorkAction.id).where(
                WorkAction.case_id == case_id,
                WorkAction.status == "Completed",
            )
        ).all()
    )
    ordered: list[WorkAction] = []
    while remaining:
        ready = [
            action
            for action in remaining.values()
            if set(action.depends_on_action_ids or []).issubset(completed)
        ]
        if not ready:
            raise ValueError("Synthetic replay found a cycle or unavailable prerequisite in the action plan.")
        for action in ready:
            ordered.append(action)
            completed.add(action.id)
            remaining.pop(action.id)
    return ordered


def _record_synthetic_matched_mv_windows(
    db: Session,
    *,
    case: IncidentCase,
    mv: EnergyBaselineMv,
) -> datetime:
    """Generate clearly synthetic, paired meter/MES evidence for a replay-only M&V window."""
    action = db.scalar(
        select(WorkAction)
        .where(
            WorkAction.case_id == case.id,
            WorkAction.domain.in_(["energy", "utilities"]),
            WorkAction.status == "Completed",
            WorkAction.started_at_utc.is_not(None),
            WorkAction.completed_at_utc.is_not(None),
        )
        .order_by(WorkAction.completed_at_utc.desc())
    )
    if not action or not action.started_at_utc or not action.completed_at_utc:
        raise ValueError("Synthetic M&V replay requires a completed action with execution timestamps.")
    baseline_start = ensure_utc(action.started_at_utc) - timedelta(hours=1)
    baseline_end = ensure_utc(action.started_at_utc) - timedelta(minutes=1)
    post_start = ensure_utc(action.completed_at_utc) + timedelta(minutes=1)
    post_end = post_start + timedelta(hours=1)
    common = {
        "plant_id": case.plant_id,
        "case_id": case.id,
        "mv_id": mv.id,
        "line_id": mv.line_id,
        "meter_boundary_id": mv.meter_boundary_id,
        "meter_quality_flag": "good",
        "production_units": 1000.0,
        "production_quality_flag": "good",
        "product_code": "DEMO-STD-PRODUCT",
        "shift_code": "DEMO-SHIFT-A",
        "production_rate_band": "nominal",
        "is_synthetic": True,
    }
    for window_type, start, end, kwh in (
        ("baseline", baseline_start, baseline_end, 500.0),
        ("post_action", post_start, post_end, 400.0),
    ):
        db.add(
            EnergyMvWindowEvidence(
                id=str(uuid.uuid4()),
                window_type=window_type,
                window_start_utc=start,
                window_end_utc=end,
                meter_kwh=kwh,
                meter_source_reference=f"synthetic-demo:utilities:{case.case_code}:{window_type}",
                production_source_reference=f"synthetic-demo:production:{case.case_code}:{window_type}",
                received_at_utc=end,
                **common,
            )
        )
    return post_end


def _get_sim(db: Session, plant_id: str = "PL-01") -> SimulationRun:
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        raise ValueError("Synthetic replay is available only for synthetic development plants.")
    sim = db.get(SimulationRun, f"SIM-{plant_id}")
    if sim is None:
        candidate = db.get(SimulationRun, "SIM-CURRENT")
        if candidate and candidate.plant_id == plant_id:
            sim = candidate
    if not sim:
        raise ValueError(f"Simulation state not initialized for plant '{plant_id}'; run seeder.")
    return sim


def _plant_compressor_sensor(plant_id: str) -> str:
    if plant_id == "PL-02":
        return "S-P2-AC-01-press"
    if plant_id == "PL-03":
        return "S-P3-AC-01-press"
    return "S-AC-01-press"


def _plant_panel_sensor(db: Session, plant_id: str, line_id: str | None = None) -> str:
    stmt = (
        select(MeterBoundary)
        .where(
            MeterBoundary.plant_id == plant_id,
            MeterBoundary.line_id == line_id if line_id else MeterBoundary.line_id.is_not(None),
        )
        .order_by(MeterBoundary.line_id)
    )
    mb = db.scalar(stmt)
    if mb:
        tag = db.scalar(
            select(TagMapping).where(
                TagMapping.plant_id == plant_id,
                TagMapping.asset_id == mb.asset_id,
                TagMapping.metric_key == "load",
                TagMapping.connector_id.is_(None),
            )
        )
        if tag:
            return tag.id
    return "S-LA-PNL-load"


def _plant_unmetered_asset(plant_id: str) -> str:
    if plant_id == "PL-02":
        return "P2-AC-02"
    if plant_id == "PL-03":
        return "P3-AC-02"
    return "AC-02"


def _replay_mes_state(db: Session, sim: SimulationRun, line_ids: list[str], running: bool, at: datetime) -> None:
    for line_id in line_ids:
        line = db.get(ProductionLine, line_id)
        if not line or line.plant_id != sim.plant_id or not line.is_synthetic:
            raise ValueError("Scenario line must belong to the synthetic plant.")
        status: Literal["running", "degraded", "stopped"] = "running" if running else "stopped"
        ingest_production_context_event(
            db, plant_id=sim.plant_id, synthetic_replay=True,
            actor=ActorContext("Production Line Supervisor", "Synthetic MES replay", sim.plant_id),
            body=ProductionContextEventRequest(
                source_id="synthetic_replay", source_ts_utc=at, line_id=line_id,
                idempotency_key=f"sim-mes:{sim.scenario_key}:{sim.step_index}:{line_id}:{status}:{at.timestamp()}",
                status=status, units_per_hour_actual=line.rated_uph if running else 0,
                output_factor=float(running), status_reason=f"Synthetic MES scenario: {status}",
            ),
        )


def _push_readings(
    db: Session,
    sensor_id: str,
    values: list[float | None],
    start_utc: datetime,
    step_s: int = 1,
    quality_flag: str = "good",
    age_offset_s: int = 0,
) -> datetime:
    tag = db.get(TagMapping, sensor_id)
    if not tag:
        raise ValueError(f"Unknown sensor '{sensor_id}'")
    if tag.connector_id is not None:
        raise ValueError(f"Synthetic replay cannot overwrite live-connected sensor '{sensor_id}'.")
    mb = db.scalar(select(MeterBoundary).where(MeterBoundary.plant_id == tag.plant_id, MeterBoundary.asset_id == tag.asset_id))
    ts = ensure_utc(start_utc)
    for idx, val in enumerate(values):
        sample_ts = ts + timedelta(seconds=idx * step_s) - timedelta(seconds=age_offset_s)
        db.add(
            TelemetryReading(
                plant_id=tag.plant_id,
                sensor_id=tag.id,
                asset_id=tag.asset_id,
                line_id=mb.line_id if mb else ("LN-A" if tag.asset_id == "LA-PNL" else None),
                ts_utc=sample_ts,
                value=val,
                unit=tag.unit,
                quality_flag=quality_flag,
                source_system=tag.source_protocol,
                config_version=tag.config_version,
                is_synthetic=True,
            )
        )
    db.flush()
    return ts + timedelta(seconds=max(0, len(values) - 1) * step_s)


def _append_sim_log(sim: SimulationRun, ts_utc: datetime, msg: str) -> None:
    entries = list(sim.log_entries or [])
    entries.append({"ts_utc": ensure_utc(ts_utc).isoformat(), "message": msg})
    sim.log_entries = entries[-60:]
    sim.updated_at_utc = utcnow()


def start_replay(
    db: Session,
    *,
    scenario_key: str,
    auto_complete: bool = False,
    actor: ActorContext,
    plant_id: str = "PL-01",
) -> dict[str, Any]:
    valid_keys = {s["key"] for s in SCENARIO_CATALOG}
    if scenario_key not in valid_keys:
        raise ValueError(f"Unknown scenario '{scenario_key}'")

    _get_sim(db, plant_id)

    reset_runtime_state(db, plant_id=plant_id)
    sim = _get_sim(db, plant_id)
    sim.scenario_key = scenario_key
    sim.status = "running"
    sim.step_index = 0
    _append_sim_log(sim, sim.sim_time_utc, f"Started scenario '{scenario_key}' on {plant_id} (auto_complete={auto_complete}).")
    db.commit()

    res = step_replay(db, actor=actor, plant_id=plant_id)
    if auto_complete:
        while sim.status == "running":
            res = step_replay(db, actor=actor, plant_id=plant_id)
    live_bus.emit_durable(
        db,
        event_type="replay_updated",
        data={"plant_id": plant_id, "scenario_key": scenario_key, "status": sim.status, "step": sim.step_index},
        plant_id=plant_id,
    )
    db.commit()
    return res


def pause_replay(db: Session, plant_id: str = "PL-01") -> SimulationRun:
    sim = _get_sim(db, plant_id)
    if sim.status == "running":
        sim.status = "paused"
        _append_sim_log(sim, sim.sim_time_utc, "Simulation paused by operator.")
        live_bus.emit_durable(
            db,
            event_type="replay_updated",
            data={"plant_id": plant_id, "scenario_key": sim.scenario_key, "status": sim.status, "step": sim.step_index},
            plant_id=plant_id,
        )
        db.commit()
    return sim


def resume_replay(db: Session, plant_id: str = "PL-01") -> SimulationRun:
    sim = _get_sim(db, plant_id)
    if sim.status == "paused":
        sim.status = "running"
        _append_sim_log(sim, sim.sim_time_utc, "Simulation resumed by operator.")
        live_bus.emit_durable(
            db,
            event_type="replay_updated",
            data={"plant_id": plant_id, "scenario_key": sim.scenario_key, "status": sim.status, "step": sim.step_index},
            plant_id=plant_id,
        )
        db.commit()
    return sim


def reset_replay(db: Session, plant_id: str = "PL-01") -> SimulationRun:
    _get_sim(db, plant_id)
    reset_runtime_state(db, plant_id=plant_id)
    sim = _get_sim(db, plant_id)
    live_bus.emit_durable(
        db,
        event_type="replay_reset",
        data={"plant_id": plant_id, "scenario_key": sim.scenario_key, "status": sim.status},
        plant_id=plant_id,
    )
    db.commit()
    return sim


def set_live_stream(db: Session, *, plant_id: str = "PL-01", active: bool) -> SimulationRun:
    sim = _get_sim(db, plant_id)
    sim.live_stream_active = active
    _append_sim_log(sim, sim.sim_time_utc, f"Continuous synthetic stream {'enabled' if active else 'paused'}.")
    live_bus.emit_durable(
        db,
        event_type="live_stream_toggled",
        data={"plant_id": plant_id, "live_stream_active": sim.live_stream_active, "status": sim.status},
        plant_id=plant_id,
    )
    db.commit()
    return sim


def tick_live_stream(db: Session, *, plant_id: str = "PL-01") -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant or not plant.is_synthetic:
        return {"ticked": False, "plant_id": plant_id, "reason": "synthetic_replay_disabled_for_live_plant"}
    sim = _get_sim(db, plant_id)
    if not sim.live_stream_active or sim.status == "paused":
        return {"ticked": False, "plant_id": plant_id, "status": sim.status}

    if sim.status == "running":
        # Delegate directly to step_replay so only one parent ReplayOrchestrator run is recorded per step.
        step_res = step_replay(
            db,
            actor=ActorContext("Recovery Coordinator", "Synthetic Live Stream"),
            plant_id=plant_id,
            _trigger_source="live_stream_step",
        )
        return {"ticked": True, "mode": "scenario_step", "plant_id": plant_id, "details": step_res}

    tick_run_id = str(uuid.uuid4())
    run_started_utc = utcnow()
    try:
        interval = max(5, int(sim.tick_interval_s or 5))
        sim.sim_time_utc = ensure_utc(sim.sim_time_utc) + timedelta(seconds=interval)
        now = sim.sim_time_utc
        comp_sensor = _plant_compressor_sensor(plant_id)
        panel_sensor = _plant_panel_sensor(db, plant_id)
        phase = now.timestamp() / 15.0
        comp_val = round(7.2 + 0.08 * math.sin(phase), 3)
        panel_val = round(235.0 + 4.5 * math.cos(phase), 2)
        readings: dict[str, float] = {}
        for sensor, value in ((comp_sensor, comp_val), (panel_sensor, panel_val)):
            tag = db.get(TagMapping, sensor)
            if tag and tag.connector_id is None:
                _push_readings(db, sensor, [value], now, step_s=1)
                readings[sensor] = value
        escalations = check_and_escalate_slas(
            db,
            now,
            plant_id=plant_id,
            parent_run_id=tick_run_id,
            trigger_kind="live_stream_sla_sweep",
            emit_when_idle=False,
        )
        sim.updated_at_utc = utcnow()
        esc_case_ids = list(dict.fromkeys(e["case_id"] for e in escalations))
        record_agent_run(
            db,
            run_id=tick_run_id,
            plant_id=plant_id,
            agent_name="LiveStreamTicker",
            trigger_kind="live_stream_tick",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            case_id=esc_case_ids[0] if len(esc_case_ids) == 1 else None,
            decision_mode="deterministic",
            model_used=False,
            summary=f"Live telemetry tick ({len(readings)} synthetic tag(s)); {len(escalations)} SLA escalation(s).",
        )
        payload = {
            "ticked": True,
            "mode": "telemetry_jitter",
            "plant_id": plant_id,
            "sim_time_utc": now.isoformat(),
            "readings": readings,
            "escalations": len(escalations),
        }
        live_bus.emit_durable(
            db,
            event_type="telemetry_tick",
            data=payload,
            plant_id=plant_id,
            case_id=esc_case_ids[0] if len(esc_case_ids) == 1 else None,
        )
        db.commit()
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="LiveStreamTicker",
            trigger_kind="live_stream_tick",
            started_at_utc=run_started_utc,
            run_id=tick_run_id,
            exc=exc,
            summary=f"Live stream tick failed ({type(exc).__name__}).",
        )
        raise
    return payload


def step_replay(
    db: Session,
    *,
    actor: ActorContext,
    plant_id: str = "PL-01",
    _trigger_source: str = "replay_step",
) -> dict[str, Any]:
    step_run_id = str(uuid.uuid4())
    run_started_utc = utcnow()
    try:
        return _step_replay_core(
            db,
            actor=actor,
            plant_id=plant_id,
            step_run_id=step_run_id,
            trigger_kind=_trigger_source,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="ReplayOrchestrator",
            trigger_kind=_trigger_source,
            started_at_utc=run_started_utc,
            run_id=step_run_id,
            exc=exc,
            summary=f"Replay step failed ({type(exc).__name__}).",
        )
        raise


def _step_replay_core(
    db: Session,
    *,
    actor: ActorContext,
    plant_id: str,
    step_run_id: str,
    trigger_kind: str,
    run_started_utc: datetime,
) -> dict[str, Any]:
    sim = _get_sim(db, plant_id)
    if sim.status == "paused":
        sim.status = "running"
    key = sim.scenario_key
    step = sim.step_index
    now = ensure_utc(sim.sim_time_utc)
    comp_sensor = _plant_compressor_sensor(plant_id)
    panel_sensor = _plant_panel_sensor(db, plant_id)
    unmetered_asset = _plant_unmetered_asset(plant_id)
    step_case_id: str | None = None
    outcome: dict[str, Any] = {"plant_id": plant_id, "scenario_key": key, "step_executed": step, "details": {}}

    if step == 0 and key != "normal_operation":
        tag = db.get(TagMapping, comp_sensor)
        if not tag:
            raise ValueError(f"Compressor tag '{comp_sensor}' not found")
        lines = get_downstream_impact_map(db, tag.asset_id, plant_id)["lines"]
        _replay_mes_state(db, sim, lines, False, now)

    if key == "normal_operation":
        now = _push_readings(db, comp_sensor, [7.2, 7.18, 7.21], now, step_s=2)
        res = process_utility_sensor_event(
            db,
            sensor_id=comp_sensor,
            idempotency_key=f"normal-{plant_id}-{step}",
            now_utc=now,
            actor=actor,
            plant_id=plant_id,
            parent_run_id=step_run_id,
        )
        step_case_id = res.get("case_id")
        sim.sim_time_utc = now + timedelta(seconds=5)
        sim.step_index += 1
        sim.status = "completed"
        _append_sim_log(sim, sim.sim_time_utc, "Normal operation verified: all signals nominal, 0 incidents opened.")
        outcome["details"] = res

    elif key == "compressor_full_recovery":
        if step == 0:
            now = _push_readings(db, comp_sensor, [4.65, 4.62, 4.58, 4.55], now, step_s=1)
            res = process_utility_sensor_event(
                db,
                sensor_id=comp_sensor,
                idempotency_key=f"sc-full-{plant_id}-drop",
                now_utc=now,
                actor=actor,
                plant_id=plant_id,
                parent_run_id=step_run_id,
            )
            step_case_id = res.get("case_id")
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, f"Step 1: {comp_sensor} pressure drop opened {res.get('case_code')}.")
            outcome["details"] = res
        elif step == 1:
            case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc())
            )
            step_case_id = case.id if case else None
            if case:
                acknowledge_case(db, case.id, ActorContext("Production Line Supervisor", "Divya Das"), now + timedelta(seconds=15), plant_id=plant_id)
                if case.status == "Pending Approval":
                    _approve_synthetic_pending_actions(
                        db,
                        case_id=case.id,
                        comment="Synthetic replay approval: isolation and technician dispatch.",
                        now_utc=now + timedelta(seconds=30),
                        plant_id=plant_id,
                    )
                for act in _assigned_actions_in_dependency_order(db, case.id):
                    _complete_synthetic_action(
                        db,
                        action=act,
                        note="Replaced leaking coupling seal on compressor header under LOTO.",
                        now_utc=now + timedelta(seconds=120),
                        evidence_desc="LOTO tag cleared + coupling pressure test passed",
                        plant_id=plant_id,
                    )
            sim.sim_time_utc = now + timedelta(seconds=150)
            sim.step_index = 2
            _append_sim_log(sim, sim.sim_time_utc, "Step 2: Owner ack, human approval, and maintenance repair recorded.")
            outcome["details"] = {"case_code": case.case_code if case else None}
        elif step == 2:
            case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc())
            )
            step_case_id = case.id if case else None
            # Push 25s of stable good pressure and restore affected lines
            now = _push_readings(db, comp_sensor, [7.15] * 6, now, step_s=5)
            if case:
                _replay_mes_state(db, sim, case.affected_lines or [], True, now)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id) if case else {}
            sim.sim_time_utc = now + timedelta(seconds=30)
            sim.step_index = 3
            _append_sim_log(sim, sim.sim_time_utc, f"Step 3: Equipment & production recovery verified -> {ver.get('status')}.")
            outcome["details"] = ver
        else:
            # Step 3: Push good comparable meter readings and verify Energy M&V + Handover
            case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc())
            )
            step_case_id = case.id if case else None
            mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all() if case else []
            target_sensor = _plant_panel_sensor(db, plant_id, line_id=mvs[0].line_id if mvs else None)
            if case and mvs:
                now = max(
                    now,
                    max(_record_synthetic_matched_mv_windows(db, case=case, mv=mv) for mv in mvs),
                )
            now = _push_readings(db, target_sensor, [228.0, 226.5, 229.0, 227.5], now, step_s=5)
            mv_statuses = []
            for mv in mvs:
                ev_mv = evaluate_energy_mv(
                    db,
                    mv.id,
                    now,
                    parent_run_id=step_run_id,
                    trigger_kind="replay_mv_evaluation",
                )
                mv_statuses.append({"mv_code": ev_mv.mv_code, "status": ev_mv.status, "kwh": ev_mv.measured_savings_kwh})
            ho = generate_shift_handover(db, actor=actor, now_utc=now, plant_id=plant_id, parent_run_id=step_run_id)
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 4
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 4: Energy M&V evaluated ({mv_statuses}) and handover {ho.handover_code} prepared.")
            outcome["details"] = {"mv": mv_statuses, "handover_code": ho.handover_code}

    elif key == "duplicate_replayed_event":
        if step == 0:
            now = _push_readings(db, comp_sensor, [4.7, 4.68, 4.65, 4.62], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"replay-key-{plant_id}-01", now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            r2 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"replay-key-{plant_id}-01", now_utc=now + timedelta(seconds=12), actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            step_case_id = r1.get("case_id")
            sim.sim_time_utc = now + timedelta(seconds=20)
            sim.step_index = 1
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Duplicate replay test: first={r1['status']}, second={r2['status']}.")
            outcome["details"] = {"first": r1, "replayed": r2}

    elif key == "stale_meter":
        if step == 0:
            now = _push_readings(db, comp_sensor, [4.6, 4.58, 4.55, 4.54], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"sc-stale-{plant_id}-01", now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            step_case_id = case.id if case else None
            if case:
                _approve_synthetic_pending_actions(db, case_id=case.id, comment="Synthetic replay approval: inspection", now_utc=now + timedelta(seconds=10), plant_id=plant_id)
                for act in _assigned_actions_in_dependency_order(db, case.id):
                    _complete_synthetic_action(db, action=act, note="Repair logged", now_utc=now + timedelta(seconds=40), plant_id=plant_id)
            sim.sim_time_utc = now + timedelta(seconds=60)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, "Step 1: Case opened & repair logged; preparing stale telemetry check.")
            outcome["details"] = r1
        else:
            case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc())
            )
            step_case_id = case.id if case else None
            # Push stale readings (60s old) and stale meter reading
            now = _push_readings(db, comp_sensor, [7.2], now, quality_flag="stale", age_offset_s=60)
            now = _push_readings(db, panel_sensor, [220.0, 220.0, 220.0], now, quality_flag="stale", age_offset_s=60)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id) if case else {}
            mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all() if case else []
            mv_out = [
                evaluate_energy_mv(
                    db,
                    m.id,
                    now,
                    parent_run_id=step_run_id,
                    trigger_kind="replay_mv_evaluation",
                ).status
                for m in mvs
            ]
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: Stale telemetry blocked recovery ({ver.get('stale_blocked')}) and M&V ({mv_out}).")
            outcome["details"] = {"verification": ver, "mv_statuses": mv_out}

    elif key == "missed_ack_escalation":
        if step == 0:
            now = _push_readings(db, comp_sensor, [4.8, 4.75, 4.72, 4.70], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"sc-ack-miss-{plant_id}-01", now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            step_case_id = r1.get("case_id")
            sim.sim_time_utc = now + timedelta(seconds=360)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, f"Step 1: Opened {r1.get('case_code')}; advancing clock +360s without owner ack.")
            outcome["details"] = r1
        else:
            esc = check_and_escalate_slas(
                db,
                now,
                plant_id=plant_id,
                parent_run_id=step_run_id,
                trigger_kind="replay_sla_check",
                emit_when_idle=True,
            )
            if len(esc) == 1:
                step_case_id = esc[0].get("case_id")
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: SLA monitor escalated {len(esc)} missed-ack case(s).")
            outcome["details"] = {"escalations": esc}

    elif key == "failed_repair_verification":
        if step == 0:
            now = _push_readings(db, comp_sensor, [5.35, 5.32, 5.28, 5.25], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"sc-fail-ver-{plant_id}-01", now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            step_case_id = case.id if case else None
            if case:
                _approve_synthetic_pending_actions(db, case_id=case.id, comment="Synthetic replay approval: repair", now_utc=now + timedelta(seconds=10), plant_id=plant_id)
                for act in _assigned_actions_in_dependency_order(db, case.id):
                    _complete_synthetic_action(db, action=act, note="Tightened valve; awaiting check", now_utc=now + timedelta(seconds=50), plant_id=plant_id)
            sim.sim_time_utc = now + timedelta(seconds=60)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, "Step 1: Repair completed while compressor pressure stays low (5.3 bar).")
            outcome["details"] = r1
        else:
            case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc())
            )
            step_case_id = case.id if case else None
            now = _push_readings(db, comp_sensor, [5.30, 5.29, 5.31], now, step_s=5)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id) if case else {}
            sim.sim_time_utc = now + timedelta(seconds=15)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: Verification failed as expected; status={ver.get('status')}, retry issued.")
            outcome["details"] = ver

    elif key == "equipment_without_production_recovery":
        if step == 0:
            now = _push_readings(db, comp_sensor, [4.6, 4.55, 4.52, 4.50], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"sc-split-rec-{plant_id}-01", now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            step_case_id = case.id if case else None
            if case:
                _approve_synthetic_pending_actions(db, case_id=case.id, comment="Synthetic replay approval: isolation and repair", now_utc=now + timedelta(seconds=10), plant_id=plant_id)
                for act in _assigned_actions_in_dependency_order(db, case.id):
                    _complete_synthetic_action(db, action=act, note="Air header restored", now_utc=now + timedelta(seconds=50), plant_id=plant_id)
            sim.sim_time_utc = now + timedelta(seconds=60)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, "Step 1: Compressor repair logged; lines remain stopped.")
            outcome["details"] = r1
        else:
            case = db.scalar(
                select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc())
            )
            step_case_id = case.id if case else None
            # Pressure stabilizes at 7.2 bar, but affected lines remain stopped!
            now = _push_readings(db, comp_sensor, [7.2] * 6, now, step_s=5)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id) if case else {}
            sim.sim_time_utc = now + timedelta(seconds=15)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: Equipment recovered={ver.get('equipment_recovered')}, Production recovered={ver.get('production_recovered')} -> case stays open.")
            outcome["details"] = ver

    elif key == "energy_mv_rejected_or_pending":
        if step == 0:
            now = _push_readings(db, comp_sensor, [4.6, 4.58, 4.55, 4.52], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id=comp_sensor, idempotency_key=f"sc-mv-{plant_id}-01", now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            step_case_id = case.id if case else None
            if case:
                _approve_synthetic_pending_actions(db, case_id=case.id, comment="Synthetic replay approval", now_utc=now + timedelta(seconds=10), plant_id=plant_id)
                for act in _assigned_actions_in_dependency_order(db, case.id):
                    _complete_synthetic_action(db, action=act, note="Fixed", now_utc=now + timedelta(seconds=40), plant_id=plant_id)
                now = _push_readings(db, comp_sensor, [7.2] * 6, now + timedelta(seconds=45), step_s=5)
                _replay_mes_state(db, sim, case.affected_lines or [], True, now)
                ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor, plant_id=plant_id, parent_run_id=step_run_id)
                mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all()
                target_sensor = _plant_panel_sensor(db, plant_id, line_id=mvs[0].line_id if mvs else None)
                now = _push_readings(db, target_sensor, [228.0], now, step_s=1)
                mv_pending = (
                    evaluate_energy_mv(
                        db,
                        mvs[0].id,
                        now,
                        force_insufficient_window=True,
                        parent_run_id=step_run_id,
                        trigger_kind="replay_mv_evaluation",
                    )
                    if mvs
                    else None
                )
                mv_unmetered = create_pending_mv_record(
                    db,
                    case_id=case.id,
                    line_id=None,
                    asset_id=unmetered_asset,
                    measure_type="air_leak_repair",
                    est_kwh=140.0,
                    est_cost=1106.0,
                    now_utc=now,
                    plant_id=plant_id,
                )
                db.flush()
                mv_rej = evaluate_energy_mv(
                    db,
                    mv_unmetered.id,
                    now,
                    parent_run_id=step_run_id,
                    trigger_kind="replay_mv_evaluation",
                )
                outcome["details"] = {
                    "case_status": ver.get("status"),
                    "mv_pending": mv_pending.status if mv_pending else None,
                    "mv_rejected": mv_rej.status,
                    "rejection_reason": mv_rej.rejection_reason,
                }
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 1
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Operational case closed while Energy M&V remained Pending and unmetered {unmetered_asset} M&V was Rejected.")

    if not (key == "missed_ack_escalation" and step in {0, 1}):
        esc = check_and_escalate_slas(
            db,
            sim.sim_time_utc,
            plant_id=plant_id,
            parent_run_id=step_run_id,
            trigger_kind="replay_sla_sweep",
            emit_when_idle=False,
        )
        if esc:
            outcome["sla_escalations"] = esc

    record_agent_run(
        db,
        run_id=step_run_id,
        plant_id=plant_id,
        agent_name="ReplayOrchestrator",
        trigger_kind=trigger_kind,
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        case_id=step_case_id,
        decision_mode="deterministic",
        model_used=False,
        summary=f"Executed replay scenario '{key}' step {step} -> sim status '{sim.status}'.",
    )
    live_bus.emit_durable(
        db,
        event_type="replay_stepped",
        data=outcome,
        plant_id=plant_id,
        case_id=step_case_id,
    )
    db.commit()
    return outcome
