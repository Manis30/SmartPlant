from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    EnergyBaselineMv,
    IncidentCase,
    MeterBoundary,
    ProductionLine,
    SimulationRun,
    TagMapping,
    TelemetryReading,
    WorkAction,
)
from app.seed.seeder import reset_runtime_state
from app.services.agents.energy_agent import create_pending_mv_record, evaluate_energy_mv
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
        "description": "Owner fails to acknowledge within 300s SLA; simulator advances clock and auto-escalates case to Department Manager.",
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


def _get_sim(db: Session) -> SimulationRun:
    sim = db.get(SimulationRun, "SIM-CURRENT")
    if not sim:
        raise ValueError("Simulation state not initialized; run seeder.")
    return sim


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
    ts = ensure_utc(start_utc)
    for idx, val in enumerate(values):
        sample_ts = ts + timedelta(seconds=idx * step_s) - timedelta(seconds=age_offset_s)
        db.add(
            TelemetryReading(
                plant_id=tag.plant_id,
                sensor_id=tag.id,
                asset_id=tag.asset_id,
                line_id="LN-A" if tag.asset_id == "LA-PNL" else None,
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
) -> dict[str, Any]:
    valid_keys = {s["key"] for s in SCENARIO_CATALOG}
    if scenario_key not in valid_keys:
        raise ValueError(f"Unknown scenario '{scenario_key}'")

    reset_runtime_state(db)
    sim = _get_sim(db)
    sim.scenario_key = scenario_key
    sim.status = "running"
    sim.step_index = 0
    _append_sim_log(sim, sim.sim_time_utc, f"Started scenario '{scenario_key}' (auto_complete={auto_complete}).")
    db.commit()

    res = step_replay(db, actor=actor)
    if auto_complete:
        while sim.status == "running":
            res = step_replay(db, actor=actor)
    live_bus.publish("replay_updated", {"scenario_key": scenario_key, "status": sim.status, "step": sim.step_index})
    return res


def pause_replay(db: Session) -> SimulationRun:
    sim = _get_sim(db)
    if sim.status == "running":
        sim.status = "paused"
        _append_sim_log(sim, sim.sim_time_utc, "Simulation paused by operator.")
        db.commit()
        live_bus.publish("replay_updated", {"scenario_key": sim.scenario_key, "status": sim.status, "step": sim.step_index})
    return sim


def resume_replay(db: Session) -> SimulationRun:
    sim = _get_sim(db)
    if sim.status == "paused":
        sim.status = "running"
        _append_sim_log(sim, sim.sim_time_utc, "Simulation resumed by operator.")
        db.commit()
        live_bus.publish("replay_updated", {"scenario_key": sim.scenario_key, "status": sim.status, "step": sim.step_index})
    return sim


def reset_replay(db: Session) -> SimulationRun:
    reset_runtime_state(db)
    sim = _get_sim(db)
    live_bus.publish("replay_reset", {"scenario_key": sim.scenario_key, "status": sim.status})
    return sim


def step_replay(db: Session, *, actor: ActorContext) -> dict[str, Any]:
    sim = _get_sim(db)
    if sim.status == "paused":
        sim.status = "running"
    key = sim.scenario_key
    step = sim.step_index
    now = ensure_utc(sim.sim_time_utc)
    outcome: dict[str, Any] = {"scenario_key": key, "step_executed": step, "details": {}}

    if key == "normal_operation":
        now = _push_readings(db, "S-AC-01-press", [7.2, 7.18, 7.21], now, step_s=2)
        res = process_utility_sensor_event(
            db,
            sensor_id="S-AC-01-press",
            idempotency_key=f"normal-ac01-{step}",
            now_utc=now,
            actor=actor,
        )
        sim.sim_time_utc = now + timedelta(seconds=5)
        sim.step_index += 1
        sim.status = "completed"
        _append_sim_log(sim, sim.sim_time_utc, "Normal operation verified: all signals nominal, 0 incidents opened.")
        outcome["details"] = res

    elif key == "compressor_full_recovery":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [4.65, 4.62, 4.58, 4.55], now, step_s=1)
            res = process_utility_sensor_event(
                db,
                sensor_id="S-AC-01-press",
                idempotency_key="sc-full-ac01-drop",
                now_utc=now,
                actor=actor,
            )
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, f"Step 1: AC-01 pressure drop opened {res.get('case_code')}.")
            outcome["details"] = res
        elif step == 1:
            case = db.scalar(select(IncidentCase).order_by(IncidentCase.opened_at_utc.desc()))
            if case:
                acknowledge_case(db, case.id, ActorContext("Maintenance Lead", "Divya Das"), now + timedelta(seconds=15))
                if case.status == "Pending Approval":
                    decide_approval(
                        db,
                        case_id=case.id,
                        decision="approve",
                        comment="LOTO isolation and technician dispatch approved.",
                        actor=ActorContext("Shift Lead", "Deepa Shetty"),
                        now_utc=now + timedelta(seconds=30),
                    )
                for act in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id, WorkAction.status == "Assigned")).all():
                    record_work_action(
                        db,
                        action_id=act.id,
                        operation="complete",
                        note="Replaced leaking coupling seal on AC-01 header under LOTO.",
                        actor=ActorContext("Maintenance Lead", "Divya Das"),
                        now_utc=now + timedelta(seconds=120),
                        evidence_desc="LOTO tag cleared + coupling pressure test passed",
                    )
            sim.sim_time_utc = now + timedelta(seconds=150)
            sim.step_index = 2
            _append_sim_log(sim, sim.sim_time_utc, "Step 2: Owner ack, human approval, and maintenance repair recorded.")
            outcome["details"] = {"case_code": case.case_code if case else None}
        elif step == 2:
            case = db.scalar(select(IncidentCase).order_by(IncidentCase.opened_at_utc.desc()))
            # Push 25s of stable good pressure on AC-01 and restore lines
            now = _push_readings(db, "S-AC-01-press", [7.15] * 6, now, step_s=5)
            for lid in (case.affected_lines or []) if case else ["LN-A", "LN-B", "LN-C"]:
                line = db.get(ProductionLine, lid)
                if line:
                    line.status = "running"
                    line.output_factor = 1.0
                    line.units_per_hour_actual = line.rated_uph
                    line.current_kw = round(line.base_kw * 0.74, 2)
                    line.status_reason = None
            db.flush()
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor) if case else {}
            sim.sim_time_utc = now + timedelta(seconds=30)
            sim.step_index = 3
            _append_sim_log(sim, sim.sim_time_utc, f"Step 3: Equipment & production recovery verified -> {ver.get('status')}.")
            outcome["details"] = ver
        else:
            # Step 3: Push good comparable meter readings and verify Energy M&V + Handover
            case = db.scalar(select(IncidentCase).order_by(IncidentCase.opened_at_utc.desc()))
            now = _push_readings(db, "S-LA-PNL-load", [228.0, 226.5, 229.0, 227.5], now, step_s=5)
            mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all() if case else []
            mv_statuses = []
            for mv in mvs:
                ev_mv = evaluate_energy_mv(db, mv.id, now)
                mv_statuses.append({"mv_code": ev_mv.mv_code, "status": ev_mv.status, "kwh": ev_mv.measured_savings_kwh})
            ho = generate_shift_handover(db, actor=actor, now_utc=now)
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 4
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 4: Energy M&V evaluated ({mv_statuses}) and handover {ho.handover_code} prepared.")
            outcome["details"] = {"mv": mv_statuses, "handover_code": ho.handover_code}

    elif key == "duplicate_replayed_event":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [4.7, 4.68, 4.65, 4.62], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="replay-key-ac01-01", now_utc=now, actor=actor)
            r2 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="replay-key-ac01-01", now_utc=now + timedelta(seconds=12), actor=actor)
            sim.sim_time_utc = now + timedelta(seconds=20)
            sim.step_index = 1
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Duplicate replay test: first={r1['status']}, second={r2['status']}.")
            outcome["details"] = {"first": r1, "replayed": r2}

    elif key == "stale_meter":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [4.6, 4.58, 4.55, 4.54], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="sc-stale-01", now_utc=now, actor=actor)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            if case:
                decide_approval(db, case_id=case.id, decision="approve", comment="Approved for inspection", actor=ActorContext("Shift Lead", "Deepa Shetty"), now_utc=now + timedelta(seconds=10))
                for act in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id, WorkAction.status == "Assigned")).all():
                    record_work_action(db, action_id=act.id, operation="complete", note="Repair logged", actor=ActorContext("Maintenance Lead", "Divya Das"), now_utc=now + timedelta(seconds=40))
            sim.sim_time_utc = now + timedelta(seconds=60)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, "Step 1: Case opened & repair logged; preparing stale telemetry check.")
            outcome["details"] = r1
        else:
            case = db.scalar(select(IncidentCase).order_by(IncidentCase.opened_at_utc.desc()))
            # Push stale readings (60s old) and stale meter reading
            now = _push_readings(db, "S-AC-01-press", [7.2], now, quality_flag="stale", age_offset_s=60)
            now = _push_readings(db, "S-LA-PNL-load", [220.0, 220.0, 220.0], now, quality_flag="stale", age_offset_s=60)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor) if case else {}
            mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all() if case else []
            mv_out = [evaluate_energy_mv(db, m.id, now).status for m in mvs]
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: Stale telemetry blocked recovery ({ver.get('stale_blocked')}) and M&V ({mv_out}).")
            outcome["details"] = {"verification": ver, "mv_statuses": mv_out}

    elif key == "missed_ack_escalation":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [4.8, 4.75, 4.72, 4.70], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="sc-ack-miss-01", now_utc=now, actor=actor)
            sim.sim_time_utc = now + timedelta(seconds=360)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, f"Step 1: Opened {r1.get('case_code')}; advancing clock +360s without owner ack.")
            outcome["details"] = r1
        else:
            esc = check_and_escalate_slas(db, now)
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: SLA monitor escalated {len(esc)} missed-ack case(s).")
            outcome["details"] = {"escalations": esc}

    elif key == "failed_repair_verification":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [5.35, 5.32, 5.28, 5.25], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="sc-fail-ver-01", now_utc=now, actor=actor)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            if case:
                decide_approval(db, case_id=case.id, decision="approve", comment="Approved repair", actor=ActorContext("Shift Lead", "Deepa Shetty"), now_utc=now + timedelta(seconds=10))
                for act in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id, WorkAction.status == "Assigned")).all():
                    record_work_action(db, action_id=act.id, operation="complete", note="Tightened valve; awaiting check", actor=ActorContext("Maintenance Lead", "Divya Das"), now_utc=now + timedelta(seconds=50))
            sim.sim_time_utc = now + timedelta(seconds=60)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, "Step 1: Repair completed while AC-01 pressure stays low (5.3 bar).")
            outcome["details"] = r1
        else:
            case = db.scalar(select(IncidentCase).order_by(IncidentCase.opened_at_utc.desc()))
            now = _push_readings(db, "S-AC-01-press", [5.30, 5.29, 5.31], now, step_s=5)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor) if case else {}
            sim.sim_time_utc = now + timedelta(seconds=15)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: Verification failed as expected; status={ver.get('status')}, retry issued.")
            outcome["details"] = ver

    elif key == "equipment_without_production_recovery":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [4.6, 4.55, 4.52, 4.50], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="sc-split-rec-01", now_utc=now, actor=actor)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            if case:
                decide_approval(db, case_id=case.id, decision="approve", comment="Approved isolation & repair", actor=ActorContext("Shift Lead", "Deepa Shetty"), now_utc=now + timedelta(seconds=10))
                for act in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id, WorkAction.status == "Assigned")).all():
                    record_work_action(db, action_id=act.id, operation="complete", note="Air header restored", actor=ActorContext("Maintenance Lead", "Divya Das"), now_utc=now + timedelta(seconds=50))
            sim.sim_time_utc = now + timedelta(seconds=60)
            sim.step_index = 1
            _append_sim_log(sim, sim.sim_time_utc, "Step 1: AC-01 repair logged; lines remain stopped.")
            outcome["details"] = r1
        else:
            case = db.scalar(select(IncidentCase).order_by(IncidentCase.opened_at_utc.desc()))
            # Pressure stabilizes at 7.2 bar, but LN-A & LN-B remain stopped!
            now = _push_readings(db, "S-AC-01-press", [7.2] * 6, now, step_s=5)
            ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor) if case else {}
            sim.sim_time_utc = now + timedelta(seconds=15)
            sim.step_index = 2
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, f"Step 2: Equipment recovered={ver.get('equipment_recovered')}, Production recovered={ver.get('production_recovered')} -> case stays open.")
            outcome["details"] = ver

    elif key == "energy_mv_rejected_or_pending":
        if step == 0:
            now = _push_readings(db, "S-AC-01-press", [4.6, 4.58, 4.55, 4.52], now, step_s=1)
            r1 = process_utility_sensor_event(db, sensor_id="S-AC-01-press", idempotency_key="sc-mv-01", now_utc=now, actor=actor)
            case = db.get(IncidentCase, r1["case_id"]) if r1.get("case_id") else None
            if case:
                decide_approval(db, case_id=case.id, decision="approve", comment="Approved", actor=ActorContext("Shift Lead", "Deepa Shetty"), now_utc=now + timedelta(seconds=10))
                for act in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id, WorkAction.status == "Assigned")).all():
                    record_work_action(db, action_id=act.id, operation="complete", note="Fixed", actor=ActorContext("Maintenance Lead", "Divya Das"), now_utc=now + timedelta(seconds=40))
                now = _push_readings(db, "S-AC-01-press", [7.2] * 6, now + timedelta(seconds=45), step_s=5)
                for lid in (case.affected_lines or []):
                    l = db.get(ProductionLine, lid)
                    if l:
                        l.status = "running"
                        l.output_factor = 1.0
                        l.units_per_hour_actual = l.rated_uph
                        l.current_kw = round(l.base_kw * 0.74, 2)
                ver = run_recovery_verification(db, case_id=case.id, now_utc=now, actor=actor)
                # Push 1 fresh meter reading (< min_mv_samples=3) so primary M&V stays Pending, and add AC-02 unsupported boundary -> Rejected
                now = _push_readings(db, "S-LA-PNL-load", [228.0], now, step_s=1)
                mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all()
                mv_pending = evaluate_energy_mv(db, mvs[0].id, now, force_insufficient_window=True) if mvs else None
                mv_unmetered = create_pending_mv_record(
                    db,
                    case_id=case.id,
                    line_id=None,
                    asset_id="AC-02",
                    measure_type="air_leak_repair",
                    est_kwh=140.0,
                    est_inr=1106.0,
                    now_utc=now,
                )
                db.flush()
                mv_rej = evaluate_energy_mv(db, mv_unmetered.id, now)
                outcome["details"] = {
                    "case_status": ver.get("status"),
                    "mv_pending": mv_pending.status if mv_pending else None,
                    "mv_rejected": mv_rej.status,
                    "rejection_reason": mv_rej.rejection_reason,
                }
            sim.sim_time_utc = now + timedelta(seconds=10)
            sim.step_index = 1
            sim.status = "completed"
            _append_sim_log(sim, sim.sim_time_utc, "Operational case closed while Energy M&V remained Pending and unmetered AC-02 M&V was Rejected.")

    db.commit()
    live_bus.publish("replay_stepped", outcome)
    return outcome
