from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, TypedDict
from zoneinfo import ZoneInfo

from langgraph.graph import END, StateGraph
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_approve, assert_can_execute
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.models import (
    AgentFinding,
    Alarm,
    AppUser,
    ApprovalRecord,
    AuditEvent,
    CaseEvent,
    EhsIncident,
    Employee,
    EnergyBaselineMv,
    EvidenceRef,
    IncidentCase,
    Notification,
    Plant,
    ProductionLine,
    ShiftHandover,
    SourceEvent,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
    VerificationRecord,
    WorkAction,
    Zone,
)
from app.services.agents.ehs_agent import create_human_reported_ehs_incident, verify_ehs_clearance
from app.services.agents.energy_agent import (
    assess_idle_load_with_boundary,
    create_pending_mv_record,
    evaluate_energy_mv,
)
from app.services.agents.production_context import (
    assess_production_context,
    verify_production_recovery,
)
from app.services.agents.utilities_agent import evaluate_sensor_event, verify_equipment_recovery
from app.services.agents.workforce_agent import (
    current_shift_for_time,
    evaluate_workforce_candidates,
    skill_for_asset,
)
from app.services.config_service import get_num_config, get_plant, get_threshold_map
from app.services.domo_client import domo_client
from app.services.event_bus import live_bus


class CoordinatorGraphState(TypedDict, total=False):
    domain: str
    event_type: str
    relevant_agents: list[str]
    sensor_id: str | None
    asset_id: str | None
    line_ids: list[str]
    is_critical: bool
    quality_ok: bool
    findings: list[dict[str, Any]]
    work_requests: list[dict[str, Any]]
    impact_data: dict[str, Any]


def _select_relevant_agents(state: CoordinatorGraphState) -> CoordinatorGraphState:
    """LangGraph node: deterministically select only the relevant domain agents for this event."""
    domain = state["domain"]
    etype = state["event_type"]
    agents: list[str] = []
    if domain == "utilities":
        agents.append("utilities")
        if state.get("line_ids"):
            agents.append("energy")
        agents.append("workforce")
    elif domain == "energy":
        agents.append("energy")
        if etype in {"ENERGY_AIR_LEAK", "ENERGY_PF"}:
            agents.append("utilities")
            agents.append("workforce")
        elif etype == "ENERGY_TOU_SHIFT":
            agents.append("workforce")
    elif domain == "workforce":
        agents.append("workforce")
        if etype == "WORKFORCE_TOU_REVIEW":
            agents.append("energy")
    elif domain == "ehs":
        agents.append("ehs")
        if state.get("is_critical") or etype == "SAFETY_EMERGENCY":
            agents.append("workforce")
    state["relevant_agents"] = agents
    return state


def _route_coordinator_graph(domain: str, event_type: str, line_ids: list[str], is_critical: bool) -> list[str]:
    """Use a lightweight LangGraph StateGraph to select relevant agents without LLM calls."""
    builder = StateGraph(CoordinatorGraphState)
    builder.add_node("select_agents", _select_relevant_agents)
    builder.set_entry_point("select_agents")
    builder.add_edge("select_agents", END)
    graph = builder.compile()
    out = graph.invoke(
        {
            "domain": domain,
            "event_type": event_type,
            "line_ids": line_ids,
            "is_critical": is_critical,
        }
    )
    return out["relevant_agents"]


def append_case_event(
    db: Session,
    case: IncidentCase,
    *,
    event_kind: str,
    to_status: str | None,
    actor_role: str,
    actor_name: str,
    summary: str,
    details: dict[str, Any] | None = None,
    at_utc: datetime | None = None,
) -> CaseEvent:
    last_seq = db.scalar(
        select(CaseEvent.seq)
        .where(CaseEvent.case_id == case.id)
        .order_by(desc(CaseEvent.seq))
        .limit(1)
    )
    seq = (last_seq or 0) + 1
    from_status = case.status
    if to_status:
        case.status = to_status
    ev = CaseEvent(
        case_id=case.id,
        seq=seq,
        event_kind=event_kind,
        from_status=from_status,
        to_status=to_status or from_status,
        actor_role=actor_role,
        actor_name=actor_name,
        summary=summary,
        details=details or {},
        created_at_utc=ensure_utc(at_utc or utcnow()),
    )
    db.add(ev)
    db.flush()
    return ev


def log_audit(
    db: Session,
    *,
    plant_id: str,
    actor_role: str,
    actor_name: str,
    kind: str,
    message: str,
    case_id: str | None = None,
    details: dict[str, Any] | None = None,
    at_utc: datetime | None = None,
) -> AuditEvent:
    aud = AuditEvent(
        plant_id=plant_id,
        case_id=case_id,
        actor_role=actor_role,
        actor_name=actor_name,
        kind=kind,
        message=message,
        details=details or {},
        created_at_utc=ensure_utc(at_utc or utcnow()),
    )
    db.add(aud)
    return aud


def create_evidence(
    db: Session,
    *,
    case_id: str | None,
    evidence_type: str,
    source: str,
    description: str,
    unit: str | None = None,
    quality_flag: str = "good",
    payload: dict[str, Any] | None = None,
    at_utc: datetime | None = None,
) -> EvidenceRef:
    cnt = len(db.scalars(select(EvidenceRef.id)).all()) + 1
    ev = EvidenceRef(
        id=str(uuid.uuid4()),
        evidence_code=f"EVD-{1000 + cnt}",
        case_id=case_id,
        evidence_type=evidence_type,
        source=source,
        description=description,
        unit=unit,
        quality_flag=quality_flag,
        payload=payload or {},
        captured_at_utc=ensure_utc(at_utc or utcnow()),
        is_synthetic=True,
    )
    db.add(ev)
    db.flush()
    return ev


def compute_priority_rank(
    plant: Plant,
    *,
    safety_critical: bool,
    severity: str,
    stopped_lines_count: int,
    output_loss_uph: float,
    max_urgency_weight: float,
    est_downtime_min: int,
    est_cost_inr: float,
    confidence: float,
    sources: list[str],
) -> tuple[float, str, dict[str, Any]]:
    """
    Deterministic incident ranking using configured weights:
    safety, production_impact, order_urgency, downtime, cost, confidence.
    Returns (score_0_100, rank_label, breakdown_with_reasons).
    """
    w = plant.priority_weights or {
        "safety": 0.25,
        "production_impact": 0.25,
        "order_urgency": 0.18,
        "downtime": 0.14,
        "cost": 0.10,
        "confidence": 0.08,
    }
    sev_score = {"Critical": 100.0, "High": 78.0, "Medium": 52.0, "Low": 25.0}.get(severity, 50.0)
    safety_sub = 100.0 if safety_critical else sev_score * 0.75
    prod_sub = min(100.0, stopped_lines_count * 30.0 + (output_loss_uph / 250.0) * 40.0)
    urgency_sub = min(100.0, (max_urgency_weight / 1.8) * 100.0)
    down_sub = min(100.0, (est_downtime_min / 60.0) * 100.0)
    cost_sub = min(100.0, (est_cost_inr / 80000.0) * 100.0)
    conf_sub = round(max(0.0, min(1.0, confidence)) * 100.0, 1)

    total = round(
        w.get("safety", 0.25) * safety_sub
        + w.get("production_impact", 0.25) * prod_sub
        + w.get("order_urgency", 0.18) * urgency_sub
        + w.get("downtime", 0.14) * down_sub
        + w.get("cost", 0.10) * cost_sub
        + w.get("confidence", 0.08) * conf_sub,
        1,
    )
    label = "P1 - Critical" if total >= 75 else "P2 - High" if total >= 55 else "P3 - Medium" if total >= 35 else "P4 - Low"
    breakdown = {
        "weights": w,
        "factors": [
            {
                "factor": "Safety priority",
                "weight": w.get("safety", 0.25),
                "raw_score": round(safety_sub, 1),
                "weighted": round(w.get("safety", 0.25) * safety_sub, 1),
                "reason": "Critical rule/safety breach" if safety_critical else f"Severity {severity}",
            },
            {
                "factor": "Production impact",
                "weight": w.get("production_impact", 0.25),
                "raw_score": round(prod_sub, 1),
                "weighted": round(w.get("production_impact", 0.25) * prod_sub, 1),
                "reason": f"{stopped_lines_count} line(s) stopped, {output_loss_uph:.1f} units/h at risk",
            },
            {
                "factor": "Order urgency",
                "weight": w.get("order_urgency", 0.18),
                "raw_score": round(urgency_sub, 1),
                "weighted": round(w.get("order_urgency", 0.18) * urgency_sub, 1),
                "reason": f"Max active order urgency weight {max_urgency_weight:.2f}",
            },
            {
                "factor": "Estimated downtime",
                "weight": w.get("downtime", 0.14),
                "raw_score": round(down_sub, 1),
                "weighted": round(w.get("downtime", 0.14) * down_sub, 1),
                "reason": f"Estimated {est_downtime_min} min downtime",
            },
            {
                "factor": "Financial & energy cost",
                "weight": w.get("cost", 0.10),
                "raw_score": round(cost_sub, 1),
                "weighted": round(w.get("cost", 0.10) * cost_sub, 1),
                "reason": f"Est. exposure ₹{est_cost_inr:,.0f}",
            },
            {
                "factor": "Signal confidence",
                "weight": w.get("confidence", 0.08),
                "raw_score": round(conf_sub, 1),
                "weighted": round(w.get("confidence", 0.08) * conf_sub, 1),
                "reason": f"{conf_sub:.0f}% deterministic rule & telemetry confidence",
            },
        ],
        "sources": sources,
    }
    return total, label, breakdown


def _find_correlatable_case(
    db: Session,
    *,
    plant_id: str,
    asset_id: str | None,
    line_ids: list[str],
    root_event_id: str | None,
    now_utc: datetime,
    corr_window_s: int,
) -> tuple[IncidentCase | None, str]:
    cutoff = ensure_utc(now_utc) - timedelta(seconds=corr_window_s)
    open_cases = db.scalars(
        select(IncidentCase)
        .where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.status != "Closed",
            IncidentCase.opened_at_utc >= cutoff,
        )
        .order_by(desc(IncidentCase.opened_at_utc))
    ).all()

    for c in open_cases:
        if asset_id and asset_id in (c.affected_assets or []):
            return c, f"Same asset '{asset_id}' within {corr_window_s}s correlation window"
        if line_ids and any(l in (c.affected_lines or []) for l in line_ids):
            return c, f"Shared affected production line(s) {line_ids} within {corr_window_s}s window"
    return None, "No open correlated case within window"


def _owner_name_for_role(db: Session, role: str, plant_id: str = "PL-01") -> str:
    user = db.scalar(select(AppUser).where(AppUser.plant_id == plant_id, AppUser.role == role))
    return user.name if user else role


def process_utility_sensor_event(
    db: Session,
    *,
    sensor_id: str,
    idempotency_key: str,
    now_utc: datetime,
    actor: ActorContext,
    plant_id: str = "PL-01",
    root_event_id: str | None = None,
) -> dict[str, Any]:
    """
    Main event-driven pipeline for a plant utility telemetry event:
    1. Validate idempotency / dedupe window
    2. Validate timestamp & data quality
    3. Deterministic rule + persistence check
    4. Asset dependency + production/order context
    5. Selective domain agents via LangGraph
    6. Rank business impact, open/update one persistent case, notify owner, gate restricted actions.
    """
    plant = get_plant(db, plant_id)
    tmap = get_threshold_map(db, plant_id)
    dedupe_s = int(get_num_config(tmap, "dedupe_window", 300.0))
    corr_s = int(get_num_config(tmap, "correlation_window", 1800.0))
    ack_sla_s = int(get_num_config(tmap, "sla_ownership_ack", 300.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    exec_sla_s = int(get_num_config(tmap, "sla_execution", 3600.0))

    sensor = db.get(TagMapping, sensor_id)
    if not sensor:
        raise ValueError(f"Unknown sensor '{sensor_id}'")

    # 1. Idempotency check within dedupe window
    dedupe_cutoff = ensure_utc(now_utc) - timedelta(seconds=dedupe_s)
    dup = db.scalar(
        select(SourceEvent)
        .where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.idempotency_key == idempotency_key,
            SourceEvent.dedupe_status == "accepted",
            SourceEvent.occurred_at_utc >= dedupe_cutoff,
        )
        .order_by(desc(SourceEvent.occurred_at_utc))
    )
    if dup:
        suppressed = SourceEvent(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            idempotency_key=idempotency_key,
            source_domain="utilities",
            event_type="UTILITY_SIGNAL_CHECK",
            asset_id=sensor.asset_id,
            zone_id=sensor.zone_id,
            root_event_id=dup.root_event_id,
            parent_event_id=dup.id,
            hop_count=0,
            occurred_at_utc=ensure_utc(now_utc),
            quality_status="good",
            dedupe_status="suppressed_duplicate",
            dedupe_of_event_id=dup.id,
            case_id=dup.case_id,
            payload={"sensor_id": sensor_id, "reason": f"Duplicate key within {dedupe_s}s dedupe window"},
            config_version=plant.config_version,
        )
        db.add(suppressed)
        log_audit(
            db,
            plant_id=plant_id,
            actor_role="Correlation Bus",
            actor_name="Dedupe Guard",
            kind="dedupe",
            case_id=dup.case_id,
            message=f"Suppressed duplicate/replayed event '{idempotency_key}' (original {dup.id}) within {dedupe_s}s window.",
            at_utc=now_utc,
        )
        db.commit()
        live_bus.publish("dedupe_suppressed", {"idempotency_key": idempotency_key, "case_id": dup.case_id})
        return {"status": "suppressed_duplicate", "duplicate_of": dup.id, "case_id": dup.case_id}

    # 2 & 3. Quality + deterministic rule + persistence check
    ut_res = evaluate_sensor_event(db, sensor_id, now_utc, plant_id)
    src_ev = SourceEvent(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        idempotency_key=idempotency_key,
        source_domain="utilities",
        event_type="UTILITY_FAULT" if ut_res.breach_confirmed else "UTILITY_SIGNAL_CHECK",
        asset_id=sensor.asset_id,
        line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
        zone_id=sensor.zone_id,
        root_event_id=root_event_id,
        hop_count=0,
        occurred_at_utc=ensure_utc(now_utc),
        quality_status=ut_res.quality_flag,
        dedupe_status="accepted",
        payload={
            "sensor_id": sensor_id,
            "value": ut_res.latest_value,
            "unit": ut_res.unit,
            "persistence": f"{ut_res.persistence_samples}/{ut_res.required_samples}",
        },
        config_version=plant.config_version,
    )
    if not src_ev.root_event_id:
        src_ev.root_event_id = src_ev.id
    db.add(src_ev)

    if not ut_res.quality_ok:
        log_audit(
            db,
            plant_id=plant_id,
            actor_role="Utilities Agent",
            actor_name="Data Quality Gate",
            kind="data_quality",
            message=ut_res.quality_details or f"Invalid telemetry quality on {sensor_id}",
            at_utc=now_utc,
        )
        db.commit()
        live_bus.publish("data_quality_alert", {"sensor_id": sensor_id, "quality_flag": ut_res.quality_flag})
        return {
            "status": "quality_rejected",
            "quality_flag": ut_res.quality_flag,
            "details": ut_res.quality_details,
            "case_id": None,
        }

    if not ut_res.breach_confirmed:
        db.commit()
        return {
            "status": "normal_or_pending_persistence",
            "persistence": f"{ut_res.persistence_samples}/{ut_res.required_samples}",
            "case_id": None,
        }

    # Update affected utility asset and production lines
    asset = db.get(UtilityAsset, sensor.asset_id)
    if asset:
        asset.state = "critical" if ut_res.is_critical else "warning"
    for lid in ut_res.affected_lines:
        line = db.get(ProductionLine, lid)
        if line:
            if ut_res.is_critical:
                line.status = "stopped"
                line.output_factor = 0.0
                line.units_per_hour_actual = 0.0
                line.current_kw = round(line.base_kw * line.standby_frac, 2)
                line.status_reason = f"{sensor.asset_id} {ut_res.rule_name} (critical)"
            else:
                line.status = "degraded"
                line.output_factor = 0.75
                line.units_per_hour_actual = round(line.rated_uph * 0.75, 1)
                line.current_kw = round(line.base_kw * 0.63, 2)
                line.status_reason = f"{sensor.asset_id} {ut_res.rule_name} (degraded)"

    # Raise Alarm
    alarm_count = len(db.scalars(select(Alarm.id)).all()) + 1
    alarm = Alarm(
        id=f"ALM-{1000 + alarm_count}",
        plant_id=plant_id,
        sensor_id=sensor_id,
        asset_id=sensor.asset_id,
        rule_code=ut_res.rule_code or "R1",
        rule_name=ut_res.rule_name or "Threshold breach",
        severity="Critical" if ut_res.is_critical else "High",
        is_critical=ut_res.is_critical,
        value=ut_res.latest_value or 0.0,
        threshold_expr=ut_res.threshold_expr or "",
        state="Active",
        probable_cause=ut_res.probable_cause,
        raised_at_utc=ensure_utc(now_utc),
        ack_due_utc=ensure_utc(now_utc) + timedelta(seconds=ack_sla_s),
    )
    db.add(alarm)

    # 4. Production Context & Order Urgency
    prod = assess_production_context(db, ut_res.affected_lines, ut_res.is_critical, now_utc, plant_id)

    # 5. Selective agent routing via LangGraph
    relevant_agents = _route_coordinator_graph(
        domain="utilities",
        event_type="UTILITY_FAULT",
        line_ids=ut_res.affected_lines,
        is_critical=ut_res.is_critical,
    )

    energy_assess = (
        assess_idle_load_with_boundary(db, ut_res.affected_lines, prod.estimated_downtime_min, now_utc, plant_id)
        if "energy" in relevant_agents
        else None
    )

    shift_id = current_shift_for_time(db, now_utc, plant_id)
    req_skill = skill_for_asset(sensor.asset_id)
    eligible_cands, excluded_cands = (
        evaluate_workforce_candidates(
            db,
            required_skill=req_skill,
            target_shift=shift_id,
            target_line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
            need_loto=True,
            case_id=None,
            request_type="MAINT_CREW_REQUIRED",
            persist=False,
            plant_id=plant_id,
        )
        if "workforce" in relevant_agents
        else ([], [])
    )

    # 6. Correlate or open ONE persistent IncidentCase
    existing_case, corr_reason = _find_correlatable_case(
        db,
        plant_id=plant_id,
        asset_id=sensor.asset_id,
        line_ids=ut_res.affected_lines,
        root_event_id=src_ev.root_event_id,
        now_utc=now_utc,
        corr_window_s=corr_s,
    )

    est_rev_loss = round(prod.revenue_at_risk_per_hr_inr * (prod.estimated_downtime_min / 60.0), 0)
    est_energy_inr = energy_assess.est_inr if (energy_assess and energy_assess.supported) else 0.0
    total_cost_exposure = est_rev_loss + est_energy_inr
    confidence = 0.94 if ut_res.history_matches else 0.88

    sources = [
        f"Tag {sensor_id} ({ut_res.latest_value:.2f} {ut_res.unit})",
        f"Dependency map ({sensor.asset_id} -> {', '.join(ut_res.affected_lines) or 'none'})",
        f"Production orders ({len(prod.impacted_orders)} active)",
        f"Meter boundaries ({', '.join(energy_assess.meter_boundaries_used) if energy_assess and energy_assess.meter_boundaries_used else 'unsupported/none'})",
        f"Synthetic roster ({len(eligible_cands)} eligible / {len(excluded_cands)} excluded)",
    ]
    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=ut_res.is_critical,
        severity=alarm.severity,
        stopped_lines_count=len(prod.stopped_lines),
        output_loss_uph=prod.total_output_loss_uph,
        max_urgency_weight=prod.max_urgency_weight,
        est_downtime_min=prod.estimated_downtime_min,
        est_cost_inr=total_cost_exposure,
        confidence=confidence,
        sources=sources,
    )

    if existing_case:
        case = existing_case
        for l in ut_res.affected_lines:
            if l not in (case.affected_lines or []):
                case.affected_lines = (case.affected_lines or []) + [l]
        if sensor.asset_id not in (case.affected_assets or []):
            case.affected_assets = (case.affected_assets or []) + [sensor.asset_id]
        for ag in relevant_agents:
            if ag not in (case.domains_involved or []):
                case.domains_involved = (case.domains_involved or []) + [ag]
        if prio_score > case.priority_score:
            case.priority_score = prio_score
            case.priority_rank_label = prio_label
            case.priority_breakdown = prio_breakdown
        append_case_event(
            db,
            case,
            event_kind="correlated",
            to_status=None,
            actor_role="Correlation Bus",
            actor_name="Recovery Coordinator",
            summary=f"Correlated {sensor.asset_id} ({sensor_id}) into existing case: {corr_reason}",
            at_utc=now_utc,
        )
        src_ev.case_id = case.id
        alarm.case_id = case.id
        db.commit()
        live_bus.publish("case_updated", {"case_id": case.id, "case_code": case.case_code})
        return {"status": "correlated", "case_id": case.id, "case_code": case.case_code}

    # Create ONE new persistent IncidentCase
    case_cnt = len(db.scalars(select(IncidentCase.id)).all()) + 1
    case_id = str(uuid.uuid4())
    case_code = f"CS-{1040 + case_cnt}"
    owner_role = ut_res.owner_role
    owner_name = _owner_name_for_role(db, owner_role, plant_id)

    business_impact = {
        "stopped_lines": prod.stopped_lines,
        "exposed_lines": prod.exposed_lines,
        "output_loss_uph": prod.total_output_loss_uph,
        "revenue_at_risk_hr_inr": prod.revenue_at_risk_per_hr_inr,
        "estimated_downtime_min": prod.estimated_downtime_min,
        "estimated_total_exposure_inr": total_cost_exposure,
        "highest_order_urgency": prod.highest_order_urgency,
        "impacted_orders": prod.impacted_orders,
        "energy_idle_supported": energy_assess.supported if energy_assess else False,
        "energy_idle_note": energy_assess.reason if energy_assess else "Not evaluated",
        "estimated_avoidable_kwh": energy_assess.est_kwh if (energy_assess and energy_assess.supported) else 0.0,
        "estimated_avoidable_inr": energy_assess.est_inr if (energy_assess and energy_assess.supported) else 0.0,
        "is_synthetic": True,
    }

    case = IncidentCase(
        id=case_id,
        case_code=case_code,
        plant_id=plant_id,
        title=f"{asset.name if asset else sensor.asset_id}: {ut_res.rule_name}" + (" (Critical)" if ut_res.is_critical else ""),
        cause=ut_res.probable_cause,
        primary_domain="utilities",
        domains_involved=relevant_agents,
        affected_zones=[sensor.zone_id],
        affected_lines=ut_res.affected_lines,
        affected_assets=[sensor.asset_id] + ut_res.downstream_assets,
        severity=alarm.severity,
        status="Detected",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=confidence,
        business_impact=business_impact,
        owner_role=owner_role,
        owner_name=owner_name,
        ack_status="Pending",
        ack_due_utc=ensure_utc(now_utc) + timedelta(seconds=ack_sla_s),
        approval_level=0,
        is_emergency=ut_res.is_critical,
        opened_at_utc=ensure_utc(now_utc),
        config_version=plant.config_version,
        is_synthetic=True,
    )
    db.add(case)
    db.flush()

    src_ev.case_id = case.id
    alarm.case_id = case.id

    ev_sensor = create_evidence(
        db,
        case_id=case.id,
        evidence_type="SENSOR",
        source=f"{sensor_id} ({sensor.source_protocol})",
        description=f"{ut_res.threshold_expr}; persisted {ut_res.persistence_samples}/{ut_res.required_samples}s (quality={ut_res.quality_flag})",
        unit=sensor.unit,
        quality_flag=ut_res.quality_flag,
        payload={"value": ut_res.latest_value, "rule": ut_res.rule_code, "history": ut_res.history_matches},
        at_utc=now_utc,
    )
    ev_orders = create_evidence(
        db,
        case_id=case.id,
        evidence_type="ORDER",
        source="Production Order Context",
        description=f"Stopped lines: {prod.stopped_lines}; output loss {prod.total_output_loss_uph} u/h; urgency {prod.highest_order_urgency}",
        payload={"orders": prod.impacted_orders},
        at_utc=now_utc,
    )

    # Append-only case events
    append_case_event(
        db,
        case,
        event_kind="detected",
        to_status="Detected",
        actor_role="Utilities Agent",
        actor_name="Deterministic Rule Engine",
        summary=f"Rule {ut_res.rule_code} confirmed on {sensor_id}: {ut_res.threshold_expr}.",
        at_utc=now_utc,
    )
    append_case_event(
        db,
        case,
        event_kind="correlated",
        to_status="Case Opened",
        actor_role="Recovery Coordinator",
        actor_name="Correlation Bus",
        summary=f"Opened unified case {case_code} ({prio_label}, score {prio_score}). Invoked agents: {', '.join(relevant_agents)}.",
        at_utc=now_utc,
    )

    # Findings per invoked agent
    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="utilities",
            finding_type="UTILITY_FAULT_DIAGNOSIS",
            title=f"{sensor.asset_id} {ut_res.rule_name}",
            summary=f"{ut_res.threshold_expr}. Probable cause: {ut_res.probable_cause}. Dependency map affects lines {', '.join(ut_res.affected_lines) or 'none'}.",
            severity=alarm.severity,
            confidence=confidence,
            evidence_ids=[ev_sensor.evidence_code, ev_orders.evidence_code],
            metrics={"value": ut_res.latest_value, "unit": sensor.unit, "affected_lines": ut_res.affected_lines, "history": ut_res.history_matches},
            is_deterministic=True,
            created_at_utc=ensure_utc(now_utc),
        )
    )

    if energy_assess:
        ev_meter = create_evidence(
            db,
            case_id=case.id,
            evidence_type="METER",
            source="Energy Meter Boundaries",
            description=energy_assess.reason,
            unit="kWh",
            quality_flag="good" if energy_assess.supported else "unsupported_boundary",
            payload={"per_line": energy_assess.per_line, "tariff": energy_assess.tariff_name},
            at_utc=now_utc,
        )
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=case.id,
                domain="energy",
                finding_type="IDLE_LOAD_ASSESSMENT",
                title="Boundary-checked standby / idle load assessment",
                summary=(
                    f"Idle load {energy_assess.total_idle_kw:.1f} kW (avoidable {energy_assess.avoidable_kw:.1f} kW) -> "
                    f"est. {energy_assess.est_kwh} kWh / ₹{energy_assess.est_inr:,.0f} (ESTIMATE — pending M&V). {energy_assess.reason}"
                    if energy_assess.supported
                    else f"Idle load calculation withheld: {energy_assess.reason}"
                ),
                severity="Medium" if energy_assess.supported else "Low",
                confidence=0.9 if energy_assess.supported else 0.4,
                evidence_ids=[ev_meter.evidence_code],
                metrics={"supported": energy_assess.supported, "est_kwh": energy_assess.est_kwh, "est_inr": energy_assess.est_inr},
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )
        if energy_assess.supported and ut_res.affected_lines:
            create_pending_mv_record(
                db,
                case_id=case.id,
                line_id=ut_res.affected_lines[0],
                asset_id=sensor.asset_id,
                measure_type="standby_cut",
                est_kwh=energy_assess.est_kwh,
                est_inr=energy_assess.est_inr,
                now_utc=now_utc,
                plant_id=plant_id,
            )

    # Persist Workforce Candidate Evaluations for this case
    chosen_cand = eligible_cands[0] if eligible_cands else None
    if "workforce" in relevant_agents:
        evaluate_workforce_candidates(
            db,
            required_skill=req_skill,
            target_shift=shift_id,
            target_line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
            need_loto=True,
            case_id=case.id,
            request_type="MAINT_CREW_REQUIRED",
            persist=True,
            plant_id=plant_id,
        )
        ev_wf = create_evidence(
            db,
            case_id=case.id,
            evidence_type="ROSTER",
            source=f"Workforce Roster ({shift_id})",
            description=f"{len(eligible_cands)} eligible, {len(excluded_cands)} excluded for {req_skill} + LOTO",
            payload={"top_candidate": chosen_cand.employee_id if chosen_cand else None},
            at_utc=now_utc,
        )
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=case.id,
                domain="workforce",
                finding_type="TECHNICIAN_ELIGIBILITY",
                title="On-shift LOTO-certified technician match",
                summary=(
                    f"Top eligible: {chosen_cand.name} ({chosen_cand.employee_id}, {chosen_cand.role}, {chosen_cand.kind}, score {chosen_cand.score}). "
                    f"Evaluated {len(eligible_cands)} eligible and {len(excluded_cands)} excluded candidates."
                    if chosen_cand
                    else f"No on-shift eligible technician found ({len(excluded_cands)} excluded); escalation required."
                ),
                severity="Medium",
                confidence=0.95 if chosen_cand else 0.7,
                evidence_ids=[ev_wf.evidence_code],
                metrics={"eligible_count": len(eligible_cands), "excluded_count": len(excluded_cands), "chosen": chosen_cand.employee_id if chosen_cand else None},
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )

    # Prepare Work Requests (one restricted action requiring human approval: equipment isolation + technician dispatch)
    act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
    work_req = WorkAction(
        id=str(uuid.uuid4()),
        action_code=f"ACT-{1000 + act_cnt}",
        case_id=case.id,
        domain="utilities",
        action_kind="ut_restore",
        title=f"Isolate (LOTO), inspect, and restore {sensor.asset_id} ({ut_res.rule_name})",
        description=(
            f"Execute under LOTO & permit-to-work. Probable cause: {ut_res.probable_cause}. "
            + (f"Assign {chosen_cand.name} ({chosen_cand.employee_id}). " if chosen_cand else "")
            + "Advisory only: AI never operates valves or compressors."
        ),
        asset_id=sensor.asset_id,
        line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
        employee_id=chosen_cand.employee_id if chosen_cand else None,
        owner_role=owner_role,
        owner_name=chosen_cand.name if chosen_cand else owner_name,
        requires_approval=True,
        restricted_action_type="equipment_isolation",
        status="Pending Approval",
        due_utc=ensure_utc(now_utc) + timedelta(seconds=exec_sla_s),
        created_at_utc=ensure_utc(now_utc),
    )
    db.add(work_req)
    db.flush()

    # If chosen candidate requires overtime/reassignment approval, create a workforce work action too
    if chosen_cand and chosen_cand.requires_approval:
        act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
        db.add(
            WorkAction(
                id=str(uuid.uuid4()),
                action_code=f"ACT-{1000 + act_cnt}",
                case_id=case.id,
                domain="workforce",
                action_kind="wf_assign",
                title=f"Approve {chosen_cand.restricted_action_type}: deploy {chosen_cand.name} ({chosen_cand.employee_id})",
                description=f"Reasons: {'; '.join(chosen_cand.reasons)}. Est. OT cost ₹{chosen_cand.est_ot_cost_inr:,.0f}.",
                asset_id=sensor.asset_id,
                line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
                employee_id=chosen_cand.employee_id,
                owner_role="Workforce Manager",
                owner_name=_owner_name_for_role(db, "Workforce Manager", plant_id),
                requires_approval=True,
                restricted_action_type=chosen_cand.restricted_action_type,
                status="Pending Approval",
                due_utc=ensure_utc(now_utc) + timedelta(seconds=exec_sla_s),
                created_at_utc=ensure_utc(now_utc),
            )
        )

    # Human Approval gate for restricted actions
    req_roles = ["Shift Lead", owner_role]
    if chosen_cand and chosen_cand.restricted_action_type == "overtime":
        req_roles.append("Workforce Manager")
    appr = ApprovalRecord(
        id=str(uuid.uuid4()),
        case_id=case.id,
        plan_version=1,
        level=0,
        action_scope=f"Restricted actions: equipment isolation ({sensor.asset_id})"
        + (f" & {chosen_cand.restricted_action_type} ({chosen_cand.employee_id})" if chosen_cand and chosen_cand.requires_approval else ""),
        restricted_action_type="equipment_isolation",
        required_roles=req_roles,
        status="Pending",
        due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
        created_at_utc=ensure_utc(now_utc),
    )
    db.add(appr)
    append_case_event(
        db,
        case,
        event_kind="approval_requested",
        to_status="Pending Approval",
        actor_role="Recovery Coordinator",
        actor_name="Approval Gate",
        summary=f"Work request {work_req.action_code} prepared; human approval required for restricted action ({appr.restricted_action_type}).",
        at_utc=now_utc,
    )

    # Optional LLM narrative (bounded, off critical path, deterministic fallback)
    fallback_narrative = (
        f"[Advisory Summary — Deterministic] {case.title}. Priority {prio_label} ({prio_score}/100). "
        f"Affected lines: {', '.join(ut_res.affected_lines) or 'none'} ({prod.total_output_loss_uph} u/h at risk). "
        f"Recommended technician: {chosen_cand.name if chosen_cand else 'Pending assignment'}. "
        "All actions require human approval and LOTO compliance."
    )
    nar = domo_client.generate_advisory_text(
        purpose="Incident plan wording",
        system_prompt="You are an advisory manufacturing operations assistant. Summarize only the provided evidence in 2-3 concise sentences. Do not invent numbers.",
        evidence_context={
            "case_code": case.case_code,
            "title": case.title,
            "priority": prio_label,
            "stopped_lines": prod.stopped_lines,
            "output_loss_uph": prod.total_output_loss_uph,
            "probable_cause": ut_res.probable_cause,
            "technician_id": chosen_cand.employee_id if chosen_cand else None,
        },
        fallback_text=fallback_narrative,
    )
    case.llm_narrative = {"plan_wording": nar.text, "source": nar.source, "model_id": nar.model_id}

    # Notify owner and start acknowledgement timer
    notif = Notification(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        case_id=case.id,
        target_roles=[owner_role, "Shift Lead"],
        severity="critical" if ut_res.is_critical else "warn",
        subject=f"[{prio_label}] {case.case_code}: {case.title}",
        body=f"Owner {owner_name} ({owner_role}) notified. Ack SLA due in {ack_sla_s // 60}m. Affected lines: {', '.join(ut_res.affected_lines)}.",
        channel="In-app notification (synthetic)",
        created_at_utc=ensure_utc(now_utc),
    )
    db.add(notif)
    log_audit(
        db,
        plant_id=plant_id,
        actor_role="Recovery Coordinator",
        actor_name="Case Engine",
        kind="case_opened",
        case_id=case.id,
        message=f"Opened {case.case_code} ({prio_label}, score {prio_score}); notified {owner_role}; ack timer started.",
        at_utc=now_utc,
    )
    db.commit()
    live_bus.publish("case_opened", {"case_id": case.id, "case_code": case.case_code, "priority": prio_label})
    return {
        "status": "case_opened",
        "case_id": case.id,
        "case_code": case.case_code,
        "alarm_id": alarm.id,
        "priority_score": prio_score,
        "priority_rank_label": prio_label,
    }


def acknowledge_case(
    db: Session,
    case_id: str,
    actor: ActorContext,
    now_utc: datetime,
) -> IncidentCase:
    case = db.get(IncidentCase, case_id)
    if not case:
        raise ValueError("Case not found")
    if case.ack_status == "Acknowledged":
        return case
    case.ack_status = "Acknowledged"
    case.ack_at_utc = ensure_utc(now_utc)
    for al in db.scalars(select(Alarm).where(Alarm.case_id == case.id, Alarm.ack_at_utc.is_(None))).all():
        al.ack_by = actor.role
        al.ack_at_utc = ensure_utc(now_utc)
    append_case_event(
        db,
        case,
        event_kind="acknowledged",
        to_status=None,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Ownership acknowledged by {actor.actor_name} ({actor.role}).",
        at_utc=now_utc,
    )
    log_audit(
        db,
        plant_id=case.plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="ack",
        message=f"{case.case_code} acknowledged by {actor.role}.",
        at_utc=now_utc,
    )
    db.commit()
    live_bus.publish("case_acknowledged", {"case_id": case.id, "case_code": case.case_code, "by": actor.role})
    return case


def check_and_escalate_slas(db: Session, now_utc: datetime, plant_id: str = "PL-01") -> list[dict[str, Any]]:
    """Check acknowledgement and approval SLA timers; escalate missed acks/approvals."""
    escalated_events: list[dict[str, Any]] = []
    open_cases = db.scalars(
        select(IncidentCase).where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.status != "Closed",
        )
    ).all()
    tmap = get_threshold_map(db, plant_id)
    mgr_sla_s = int(get_num_config(tmap, "sla_manager_approval", 1800.0))

    for case in open_cases:
        if case.ack_status == "Pending" and case.ack_due_utc and ensure_utc(now_utc) > ensure_utc(case.ack_due_utc):
            case.ack_status = "Breached"
            case.escalated = True
            prev_lvl = case.approval_level
            case.approval_level = min(2, case.approval_level + 1)
            target_role = ["Shift Lead", "Department Manager", "Plant Head"][case.approval_level]
            for al in db.scalars(select(Alarm).where(Alarm.case_id == case.id, Alarm.ack_at_utc.is_(None))).all():
                al.ack_breached = True
            append_case_event(
                db,
                case,
                event_kind="escalated",
                to_status="Escalated" if case.status == "Pending Approval" else None,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                summary=f"Owner acknowledgement SLA missed (due {ensure_utc(case.ack_due_utc).isoformat()}). Escalated level {prev_lvl} -> {case.approval_level} ({target_role}).",
                at_utc=now_utc,
            )
            db.add(
                Notification(
                    id=str(uuid.uuid4()),
                    plant_id=plant_id,
                    case_id=case.id,
                    target_roles=[target_role, "Plant Head"],
                    severity="critical",
                    subject=f"ESCALATION: {case.case_code} missed owner acknowledgement",
                    body=f"Case escalated to {target_role} due to missed acknowledgement timer.",
                    created_at_utc=ensure_utc(now_utc),
                )
            )
            # Also update any pending approval record
            pend_appr = db.scalar(
                select(ApprovalRecord).where(ApprovalRecord.case_id == case.id, ApprovalRecord.status == "Pending")
            )
            if pend_appr:
                pend_appr.level = case.approval_level
                pend_appr.required_roles = [target_role, "Plant Head"] if case.approval_level == 1 else ["Plant Head"]
                pend_appr.due_utc = ensure_utc(now_utc) + timedelta(seconds=mgr_sla_s)
            log_audit(
                db,
                plant_id=plant_id,
                case_id=case.id,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                kind="escalation",
                message=f"{case.case_code} escalated to {target_role} (missed owner acknowledgement).",
                at_utc=now_utc,
            )
            escalated_events.append({"case_id": case.id, "case_code": case.case_code, "to_role": target_role, "reason": "missed_ack"})

        # Approval deadlines are independent from acknowledgement deadlines. Move an
        # overdue approval to the next authority level so a restricted action cannot
        # remain silently blocked. At the final level, keep the request actionable
        # for the Plant Head and renew its deadline instead of creating duplicate
        # pending approval records on every monitor pass.
        pending_approval = db.scalar(
            select(ApprovalRecord)
            .where(ApprovalRecord.case_id == case.id, ApprovalRecord.status == "Pending")
            .order_by(desc(ApprovalRecord.created_at_utc))
        )
        if (
            pending_approval
            and pending_approval.due_utc
            and ensure_utc(now_utc) > ensure_utc(pending_approval.due_utc)
        ):
            previous_level = pending_approval.level
            missed_due_utc = ensure_utc(pending_approval.due_utc)
            next_level = min(2, max(case.approval_level, pending_approval.level) + 1)
            target_role = ["Shift Lead", "Department Manager", "Plant Head"][next_level]
            case.approval_level = next_level
            case.escalated = True

            if next_level > previous_level:
                pending_approval.status = "Escalated"
                db.add(
                    ApprovalRecord(
                        id=str(uuid.uuid4()),
                        case_id=case.id,
                        plan_version=pending_approval.plan_version,
                        level=next_level,
                        action_scope=pending_approval.action_scope,
                        restricted_action_type=pending_approval.restricted_action_type,
                        required_roles=[target_role, "Plant Head"] if next_level == 1 else ["Plant Head"],
                        status="Pending",
                        due_utc=ensure_utc(now_utc) + timedelta(seconds=mgr_sla_s),
                        created_at_utc=ensure_utc(now_utc),
                    )
                )
            else:
                # Already at Plant Head level: leave one pending request that can
                # still be decided, and start a fresh SLA window for the next check.
                pending_approval.required_roles = ["Plant Head"]
                pending_approval.due_utc = ensure_utc(now_utc) + timedelta(seconds=mgr_sla_s)

            summary = (
                f"Approval SLA missed (due {missed_due_utc.isoformat()}); "
                f"restricted action escalated to {target_role}."
            )
            append_case_event(
                db,
                case,
                event_kind="approval_sla_escalated",
                to_status="Escalated" if case.status == "Pending Approval" else None,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                summary=summary,
                at_utc=now_utc,
            )
            db.add(
                Notification(
                    id=str(uuid.uuid4()),
                    plant_id=plant_id,
                    case_id=case.id,
                    target_roles=[target_role] if target_role == "Plant Head" else [target_role, "Plant Head"],
                    severity="critical",
                    subject=f"ESCALATION: {case.case_code} approval is overdue",
                    body=f"Restricted action approval escalated to {target_role} after its SLA expired.",
                    created_at_utc=ensure_utc(now_utc),
                )
            )
            log_audit(
                db,
                plant_id=plant_id,
                case_id=case.id,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                kind="approval_escalation",
                message=f"{case.case_code} approval escalated to {target_role} after missing its SLA.",
                at_utc=now_utc,
            )
            escalated_events.append(
                {"case_id": case.id, "case_code": case.case_code, "to_role": target_role, "reason": "missed_approval"}
            )

    if escalated_events:
        db.commit()
        live_bus.publish("sla_escalated", {"events": escalated_events})
    return escalated_events


def decide_approval(
    db: Session,
    *,
    case_id: str,
    decision: str,  # approve, revise, reject, escalate
    comment: str,
    actor: ActorContext,
    now_utc: datetime,
) -> IncidentCase:
    case = db.get(IncidentCase, case_id)
    if not case:
        raise ValueError("Case not found")
    appr = db.scalar(
        select(ApprovalRecord)
        .where(ApprovalRecord.case_id == case.id, ApprovalRecord.status == "Pending")
        .order_by(desc(ApprovalRecord.created_at_utc))
    )
    if not appr:
        raise ValueError("No pending approval found on this case.")

    assert_can_approve(actor.role, appr.level, appr.required_roles, case.domains_involved)

    tmap = get_threshold_map(db, case.plant_id)
    max_rev = int(get_num_config(tmap, "max_plan_revisions", 2.0))
    supervisor_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    manager_sla_s = int(get_num_config(tmap, "sla_manager_approval", 1800.0))

    if decision == "approve":
        appr.status = "Approved"
        appr.decided_by_role = actor.role
        appr.decided_by_name = actor.actor_name
        appr.decision_comment = comment
        appr.decided_at_utc = ensure_utc(now_utc)
        for act in db.scalars(
            select(WorkAction).where(WorkAction.case_id == case.id, WorkAction.status == "Pending Approval")
        ).all():
            act.status = "Assigned"
            if act.employee_id:
                emp = db.get(Employee, act.employee_id)
                if emp:
                    emp.assigned_case_id = case.id
        append_case_event(
            db,
            case,
            event_kind="approved",
            to_status="Approved",
            actor_role=actor.role,
            actor_name=actor.actor_name,
            summary=f"Approved restricted action plan v{appr.plan_version} ({appr.restricted_action_type}). {comment}",
            at_utc=now_utc,
        )
    elif decision == "escalate":
        appr.status = "Escalated"
        appr.decided_by_role = actor.role
        appr.decided_by_name = actor.actor_name
        appr.decision_comment = comment
        appr.decided_at_utc = ensure_utc(now_utc)
        case.approval_level = min(2, case.approval_level + 1)
        case.escalated = True
        next_role = ["Shift Lead", "Department Manager", "Plant Head"][case.approval_level]
        db.add(
            ApprovalRecord(
                id=str(uuid.uuid4()),
                case_id=case.id,
                plan_version=appr.plan_version,
                level=case.approval_level,
                action_scope=appr.action_scope,
                restricted_action_type=appr.restricted_action_type,
                required_roles=[next_role, "Plant Head"] if case.approval_level == 1 else ["Plant Head"],
                status="Pending",
                due_utc=ensure_utc(now_utc) + timedelta(seconds=manager_sla_s),
                created_at_utc=ensure_utc(now_utc),
            )
        )
        append_case_event(
            db,
            case,
            event_kind="escalated",
            to_status="Escalated",
            actor_role=actor.role,
            actor_name=actor.actor_name,
            summary=f"Manually escalated to {next_role}: {comment}",
            at_utc=now_utc,
        )
    elif decision in {"revise", "reject"}:
        appr.status = "Revision Requested" if decision == "revise" else "Rejected"
        appr.decided_by_role = actor.role
        appr.decided_by_name = actor.actor_name
        appr.decision_comment = comment
        appr.decided_at_utc = ensure_utc(now_utc)
        if case.revision_count >= max_rev:
            case.approval_level = min(2, case.approval_level + 1)
            case.escalated = True
            next_role = ["Shift Lead", "Department Manager", "Plant Head"][case.approval_level]
            db.add(
                ApprovalRecord(
                    id=str(uuid.uuid4()),
                    case_id=case.id,
                    plan_version=appr.plan_version + 1,
                    level=case.approval_level,
                    action_scope=appr.action_scope,
                    restricted_action_type=appr.restricted_action_type,
                    required_roles=[next_role, "Plant Head"] if case.approval_level == 1 else ["Plant Head"],
                    status="Pending",
                    due_utc=ensure_utc(now_utc) + timedelta(seconds=manager_sla_s),
                    created_at_utc=ensure_utc(now_utc),
                )
            )
            append_case_event(
                db,
                case,
                event_kind="escalated",
                to_status="Escalated",
                actor_role="Approval Gate",
                actor_name="Revision Limit Guard",
                summary=f"Max {max_rev} revisions reached; escalated to {next_role}.",
                at_utc=now_utc,
            )
        else:
            case.revision_count += 1
            db.add(
                ApprovalRecord(
                    id=str(uuid.uuid4()),
                    case_id=case.id,
                    plan_version=appr.plan_version + 1,
                    level=case.approval_level,
                    action_scope=appr.action_scope + f" (Revised v{appr.plan_version + 1})",
                    restricted_action_type=appr.restricted_action_type,
                    required_roles=appr.required_roles,
                    status="Pending",
                    due_utc=ensure_utc(now_utc)
                    + timedelta(seconds=manager_sla_s if appr.level >= 1 else supervisor_sla_s),
                    created_at_utc=ensure_utc(now_utc),
                )
            )
            append_case_event(
                db,
                case,
                event_kind="revision_requested",
                to_status="Pending Approval",
                actor_role=actor.role,
                actor_name=actor.actor_name,
                summary=f"Revision {case.revision_count}/{max_rev} requested ({comment}); revised plan v{appr.plan_version + 1} submitted.",
                at_utc=now_utc,
            )
    else:
        raise ValueError(f"Unsupported approval decision '{decision}'")

    log_audit(
        db,
        plant_id=case.plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="approval",
        message=f"{case.case_code} approval decision '{decision}' by {actor.role}: {comment}",
        at_utc=now_utc,
    )
    db.commit()
    live_bus.publish("approval_decided", {"case_id": case.id, "decision": decision, "status": case.status})
    return case


def record_work_action(
    db: Session,
    *,
    action_id: str,
    operation: str,  # start, note, complete, fail
    note: str,
    actor: ActorContext,
    now_utc: datetime,
    evidence_desc: str | None = None,
) -> WorkAction:
    action = db.get(WorkAction, action_id)
    if not action:
        raise ValueError("Work action not found")
    assert_can_execute(actor.role, action.domain)
    case = db.get(IncidentCase, action.case_id)
    if not case:
        raise ValueError("Parent case not found")

    if action.status == "Pending Approval":
        raise ValueError("Work action requires human approval before execution.")

    if operation == "start":
        if action.status not in {"Assigned", "In Progress"}:
            raise ValueError(f"Cannot start action in status '{action.status}'")
        action.status = "In Progress"
        action.started_at_utc = action.started_at_utc or ensure_utc(now_utc)
        action.owner_name = actor.actor_name
        notes = list(action.notes or [])
        notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": note or "Work started under LOTO."})
        action.notes = notes
        if action.asset_id:
            asset = db.get(UtilityAsset, action.asset_id)
            if asset:
                asset.state = "action"
        append_case_event(
            db,
            case,
            event_kind="execution_started",
            to_status="In Execution",
            actor_role=actor.role,
            actor_name=actor.actor_name,
            summary=f"Action {action.action_code} started by {actor.actor_name} ({actor.role}).",
            at_utc=now_utc,
        )
    elif operation == "note":
        notes = list(action.notes or [])
        notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": note})
        action.notes = notes
    elif operation == "complete":
        if action.status == "Assigned":
            action.started_at_utc = ensure_utc(now_utc)
        action.status = "Completed"
        action.completed_at_utc = ensure_utc(now_utc)
        notes = list(action.notes or [])
        notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": note or "Corrective maintenance completed."})
        action.notes = notes
        ev = create_evidence(
            db,
            case_id=case.id,
            evidence_type="WORK_LOG",
            source=f"{actor.actor_name} ({actor.role})",
            description=evidence_desc or f"Completion evidence for {action.action_code}: {note or action.title}",
            at_utc=now_utc,
        )
        action.evidence_ids = list(action.evidence_ids or []) + [ev.evidence_code]
        if action.employee_id:
            emp = db.get(Employee, action.employee_id)
            if emp and emp.assigned_case_id == case.id:
                emp.assigned_case_id = None
        if action.domain == "ehs":
            for inc in db.scalars(select(EhsIncident).where(EhsIncident.case_id == case.id)).all():
                inc.hazard_cleared = True
                inc.capa_status = "Closed"
                inc.cleared_at_utc = ensure_utc(now_utc)
        append_case_event(
            db,
            case,
            event_kind="execution_completed",
            to_status="Pending Verification",
            actor_role=actor.role,
            actor_name=actor.actor_name,
            summary=f"Action {action.action_code} completed with evidence {ev.evidence_code}.",
            at_utc=now_utc,
        )
    elif operation == "fail":
        action.status = "Failed"
        notes = list(action.notes or [])
        notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": f"FAILED: {note}"})
        action.notes = notes
        append_case_event(
            db,
            case,
            event_kind="execution_failed",
            to_status="Escalated",
            actor_role=actor.role,
            actor_name=actor.actor_name,
            summary=f"Action {action.action_code} failed: {note}",
            at_utc=now_utc,
        )
    else:
        raise ValueError(f"Unsupported operation '{operation}'")

    log_audit(
        db,
        plant_id=case.plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="action",
        message=f"{action.action_code} {operation} by {actor.role}: {note}",
        at_utc=now_utc,
    )
    db.commit()
    live_bus.publish("action_updated", {"case_id": case.id, "action_id": action.id, "status": action.status})
    return action


def run_recovery_verification(
    db: Session,
    *,
    case_id: str,
    now_utc: datetime,
    actor: ActorContext,
) -> dict[str, Any]:
    """
    Independently verify:
    1) Equipment recovery (Utilities 20s stable + good quality)
    2) Production recovery (affected lines resumed output)
    3) EHS / Workforce clearance if applicable.
    Energy M&V stays separate and never blocks operational closure.
    If pressure recovers while production remains stopped, case stays open and routes next investigation.
    """
    case = db.get(IncidentCase, case_id)
    if not case:
        raise ValueError("Case not found")

    tmap = get_threshold_map(db, case.plant_id)
    max_retries = int(get_num_config(tmap, "max_verification_retries", 2.0))

    case.verification_attempts += 1
    att = case.verification_attempts

    # 1. Equipment recovery (Utilities)
    ut_ok, ut_stale_blocked, ut_checks, ut_expl = (
        verify_equipment_recovery(db, case.affected_assets or [], now_utc, case.plant_id)
        if "utilities" in (case.domains_involved or []) or case.affected_assets
        else (True, False, [{"name": "No utility equipment attached", "ok": True, "detail": "N/A"}], "Not applicable")
    )
    case.equipment_recovered = ut_ok
    ut_rec = VerificationRecord(
        id=str(uuid.uuid4()),
        case_id=case.id,
        attempt=att,
        domain="utilities",
        check_category="equipment_recovery",
        status="Blocked_Stale_Data" if ut_stale_blocked else ("Passed" if ut_ok else "Failed"),
        checks=ut_checks,
        explanation=ut_expl,
        verified_at_utc=ensure_utc(now_utc),
    )
    db.add(ut_rec)

    # 2. Production recovery (separate from utilities pressure!)
    prod_ok, prod_checks, next_inv = verify_production_recovery(db, case.affected_lines or [], case.plant_id)
    case.production_recovered = prod_ok
    case.next_investigation = next_inv if (ut_ok and not prod_ok) else None
    prod_rec = VerificationRecord(
        id=str(uuid.uuid4()),
        case_id=case.id,
        attempt=att,
        domain="production",
        check_category="production_recovery",
        status="Passed" if prod_ok else "Failed",
        checks=prod_checks,
        explanation=next_inv or ("Production lines resumed normal output." if prod_ok else "Production output remains stopped/degraded."),
        verified_at_utc=ensure_utc(now_utc),
    )
    db.add(prod_rec)

    # 3. EHS clearance if applicable
    ehs_ok = True
    if "ehs" in (case.domains_involved or []):
        ehs_ok, ehs_checks, ehs_expl = verify_ehs_clearance(db, case.id)
        db.add(
            VerificationRecord(
                id=str(uuid.uuid4()),
                case_id=case.id,
                attempt=att,
                domain="ehs",
                check_category="ehs_clearance",
                status="Passed" if ehs_ok else "Failed",
                checks=ehs_checks,
                explanation=ehs_expl,
                verified_at_utc=ensure_utc(now_utc),
            )
        )

    if ut_ok and prod_ok and ehs_ok:
        case.closed_at_utc = ensure_utc(now_utc)
        case.next_investigation = None
        append_case_event(
            db,
            case,
            event_kind="verified_and_closed",
            to_status="Closed",
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary="Equipment recovery and production output recovery both verified. Operational case closed (Energy M&V tracked separately).",
            at_utc=now_utc,
        )
        log_audit(
            db,
            plant_id=case.plant_id,
            case_id=case.id,
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            kind="case_closed",
            message=f"{case.case_code} verified and operationally closed.",
            at_utc=now_utc,
        )
        db.commit()
        live_bus.publish("case_closed", {"case_id": case.id, "case_code": case.case_code})
        return {"status": "Closed", "equipment_recovered": True, "production_recovered": True, "next_investigation": None}

    # Partial recovery: pressure recovered while production remains stopped -> continue case & route next investigation
    if ut_ok and not prod_ok:
        act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
        existing_follow = db.scalar(
            select(WorkAction).where(
                WorkAction.case_id == case.id,
                WorkAction.action_kind == "prod_restart_check",
                WorkAction.status.in_(["Assigned", "In Progress"]),
            )
        )
        if not existing_follow:
            db.add(
                WorkAction(
                    id=str(uuid.uuid4()),
                    action_code=f"ACT-{1000 + act_cnt}",
                    case_id=case.id,
                    domain="utilities",
                    action_kind="prod_restart_check",
                    title=f"Investigate stopped lines ({', '.join(case.affected_lines or [])}) after air recovery",
                    description=next_inv or "Inspect feeder power panels, CNC interlock resets, and line readiness.",
                    line_id=(case.affected_lines or [None])[0],
                    owner_role="Shift Lead",
                    owner_name=_owner_name_for_role(db, "Shift Lead", case.plant_id),
                    requires_approval=False,
                    status="Assigned",
                    created_at_utc=ensure_utc(now_utc),
                )
            )
        append_case_event(
            db,
            case,
            event_kind="partial_recovery",
            to_status="Verification Failed",
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary=next_inv or "Equipment recovered, production remains stopped; routed next investigation.",
            at_utc=now_utc,
        )
        db.commit()
        live_bus.publish("partial_recovery", {"case_id": case.id, "next_investigation": next_inv})
        return {
            "status": case.status,
            "equipment_recovered": True,
            "production_recovered": False,
            "next_investigation": next_inv,
        }

    # Failed equipment verification (or blocked by stale data)
    case.verification_failures += 1
    if case.verification_failures <= max_retries and not ut_stale_blocked:
        case.approval_level = min(2, case.approval_level + 1)
        case.escalated = True
        # Re-open / create retry work action
        last_act = db.scalar(
            select(WorkAction)
            .where(WorkAction.case_id == case.id, WorkAction.action_kind == "ut_restore")
            .order_by(desc(WorkAction.created_at_utc))
        )
        if last_act:
            last_act.status = "Superseded"
            act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
            db.add(
                WorkAction(
                    id=str(uuid.uuid4()),
                    action_code=f"ACT-{1000 + act_cnt}",
                    case_id=case.id,
                    domain=last_act.domain,
                    action_kind=last_act.action_kind,
                    title=f"Retry #{case.verification_failures}: {last_act.title}",
                    description=f"Verification failed ({ut_expl}). Re-inspect and restore.",
                    asset_id=last_act.asset_id,
                    line_id=last_act.line_id,
                    employee_id=last_act.employee_id,
                    owner_role=last_act.owner_role,
                    owner_name=last_act.owner_name,
                    requires_approval=False,
                    status="Assigned",
                    retry_count=last_act.retry_count + 1,
                    created_at_utc=ensure_utc(now_utc),
                )
            )
        append_case_event(
            db,
            case,
            event_kind="verification_failed",
            to_status="Verification Failed",
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary=f"Verification attempt {att} failed ({ut_expl}). Escalated and created retry action ({case.verification_failures}/{max_retries}).",
            at_utc=now_utc,
        )
    else:
        if not ut_stale_blocked:
            case.plant_head_hold = True
            case.approval_level = 2
            case.escalated = True
        append_case_event(
            db,
            case,
            event_kind="verification_blocked" if ut_stale_blocked else "plant_head_hold",
            to_status="Verification Failed",
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary=(
                f"Verification blocked by stale/missing telemetry ({ut_expl}). Case remains open."
                if ut_stale_blocked
                else f"Verification retries exhausted ({case.verification_failures}); escalated to Plant Head hold."
            ),
            at_utc=now_utc,
        )

    db.commit()
    live_bus.publish("verification_failed", {"case_id": case.id, "stale_blocked": ut_stale_blocked})
    return {
        "status": case.status,
        "equipment_recovered": ut_ok,
        "production_recovered": prod_ok,
        "stale_blocked": ut_stale_blocked,
        "next_investigation": case.next_investigation,
    }


def open_ehs_human_case(
    db: Session,
    *,
    zone_id: str,
    incident_type: str,
    severity: str,
    description: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> IncidentCase:
    """Entry point for human-reported EHS incidents (no live CCTV claimed)."""
    plant = get_plant(db, plant_id)
    zone = db.get(Zone, zone_id)
    if not zone:
        raise ValueError(f"Zone '{zone_id}' not found")

    case_cnt = len(db.scalars(select(IncidentCase.id)).all()) + 1
    case_id = str(uuid.uuid4())
    case_code = f"CS-{1040 + case_cnt}"
    ehs_owner = _owner_name_for_role(db, "EHS Officer", plant_id)

    relevant_agents = _route_coordinator_graph(
        domain="ehs",
        event_type="SAFETY_EMERGENCY" if severity == "Critical" else "SAFETY_HAZARD",
        line_ids=[zone.line_id] if zone.line_id else [],
        is_critical=(severity == "Critical"),
    )

    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=(severity == "Critical"),
        severity=severity,
        stopped_lines_count=1 if (severity == "Critical" and zone.line_id) else 0,
        output_loss_uph=42.0 if zone.line_id else 0.0,
        max_urgency_weight=1.5,
        est_downtime_min=30 if severity == "Critical" else 10,
        est_cost_inr=25000.0 if severity == "Critical" else 5000.0,
        confidence=0.95,
        sources=[f"Human EHS report ({actor.role})", f"Zone {zone_id} ({zone.name})"],
    )

    case = IncidentCase(
        id=case_id,
        case_code=case_code,
        plant_id=plant_id,
        title=f"EHS ({incident_type}) — {zone.name}",
        cause=description,
        primary_domain="ehs",
        domains_involved=relevant_agents,
        affected_zones=[zone_id],
        affected_lines=[zone.line_id] if zone.line_id else [],
        affected_assets=[],
        severity=severity,
        status="Case Opened",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=0.95,
        business_impact={"human_reported": True, "live_cctv_claimed": False, "is_synthetic": True},
        owner_role="EHS Officer",
        owner_name=ehs_owner,
        ack_status="Pending",
        ack_due_utc=ensure_utc(now_utc) + timedelta(seconds=300),
        is_emergency=(severity == "Critical"),
        opened_at_utc=ensure_utc(now_utc),
        config_version=plant.config_version,
        is_synthetic=True,
    )
    db.add(case)
    db.flush()

    inc, ev = create_human_reported_ehs_incident(
        db,
        zone_id=zone_id,
        incident_type=incident_type,
        severity=severity,
        description=description,
        reported_by_role=actor.role,
        reported_by_name=actor.actor_name,
        case_id=case.id,
        now_utc=now_utc,
        plant_id=plant_id,
    )

    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="ehs",
            finding_type="HUMAN_REPORTED_EHS",
            title=f"{inc.ehs_code}: {incident_type}",
            summary=f"{description}. Certified procedure authoritative: {inc.emergency_procedure_ref}.",
            severity=severity,
            confidence=0.95,
            evidence_ids=[ev.evidence_code],
            metrics={"zone_id": zone_id, "capa_status": inc.capa_status},
            is_deterministic=True,
            created_at_utc=ensure_utc(now_utc),
        )
    )

    act_cnt = len(db.scalars(select(WorkAction.id)).all()) + 1
    db.add(
        WorkAction(
            id=str(uuid.uuid4()),
            action_code=f"ACT-{1000 + act_cnt}",
            case_id=case.id,
            domain="ehs",
            action_kind="ehs_capa",
            title=f"Clear hazard & complete CAPA for {inc.ehs_code} ({zone.name})",
            description=f"Follow {inc.emergency_procedure_ref}. Document clearance evidence.",
            line_id=zone.line_id,
            owner_role="EHS Officer",
            owner_name=ehs_owner,
            requires_approval=True,
            restricted_action_type="equipment_isolation" if severity == "Critical" else "schedule_change",
            status="Pending Approval",
            created_at_utc=ensure_utc(now_utc),
        )
    )
    db.add(
        ApprovalRecord(
            id=str(uuid.uuid4()),
            case_id=case.id,
            plan_version=1,
            level=0,
            action_scope=f"EHS corrective action & CAPA ({inc.ehs_code})",
            restricted_action_type="equipment_isolation" if severity == "Critical" else "schedule_change",
            required_roles=["EHS Officer", "Shift Lead"],
            status="Pending",
            created_at_utc=ensure_utc(now_utc),
        )
    )
    append_case_event(
        db,
        case,
        event_kind="ehs_reported",
        to_status="Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Human-reported EHS incident {inc.ehs_code} logged with synthetic evidence {ev.evidence_code}.",
        at_utc=now_utc,
    )
    db.commit()
    live_bus.publish("ehs_incident_opened", {"case_id": case.id, "ehs_code": inc.ehs_code})
    return case


def generate_shift_handover(
    db: Session,
    *,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
) -> ShiftHandover:
    plant = get_plant(db, plant_id)
    cur_sh = current_shift_for_time(db, now_utc, plant_id)
    next_sh = {"SH-A": "SH-B", "SH-B": "SH-C", "SH-C": "SH-A"}.get(cur_sh, "SH-B")

    open_cases = db.scalars(
        select(IncidentCase)
        .where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed")
        .order_by(desc(IncidentCase.priority_score))
    ).all()
    pending_mvs = db.scalars(
        select(EnergyBaselineMv).where(EnergyBaselineMv.status != "Verified")
    ).all()
    open_ehs = db.scalars(
        select(EhsIncident).where(EhsIncident.plant_id == plant_id, EhsIncident.hazard_cleared == False)  # noqa: E712
    ).all()

    unresolved_payload = []
    for c in open_cases:
        next_act = db.scalar(
            select(WorkAction)
            .where(WorkAction.case_id == c.id, WorkAction.status.in_(["Pending Approval", "Assigned", "In Progress"]))
            .order_by(WorkAction.created_at_utc)
        )
        last_ev = db.scalar(
            select(CaseEvent).where(CaseEvent.case_id == c.id).order_by(desc(CaseEvent.seq)).limit(1)
        )
        unresolved_payload.append(
            {
                "case_id": c.id,
                "case_code": c.case_code,
                "title": c.title,
                "status": c.status,
                "priority_rank": c.priority_rank_label,
                "owner": f"{c.owner_name} ({c.owner_role})",
                "ack_status": c.ack_status,
                "last_verified_state": last_ev.summary if last_ev else c.status,
                "next_action": next_act.title if next_act else (c.next_investigation or "Review verification"),
                "opened_at_local": to_plant_local_iso(c.opened_at_utc, plant.timezone),
            }
        )

    mv_payload = [
        {
            "mv_code": m.mv_code,
            "line_id": m.line_id,
            "status": m.status,
            "est_kwh": m.est_kwh,
            "est_inr": m.est_inr,
            "reason": m.rejection_reason or "Awaiting comparable post-action window",
        }
        for m in pending_mvs
    ]
    ehs_payload = [
        {
            "ehs_code": e.ehs_code,
            "zone_id": e.zone_id,
            "incident_type": e.incident_type,
            "capa_status": e.capa_status,
        }
        for e in open_ehs
    ]

    score = max(0, 100 - len(open_cases) * 12 - len(open_ehs) * 10 - len(pending_mvs) * 4)
    notes = []
    if open_cases:
        notes.append(f"{len(open_cases)} unresolved operational case(s) carried forward with original SLA timestamps.")
    if pending_mvs:
        notes.append(f"{len(pending_mvs)} energy M&V record(s) remain Pending/Rejected (not counted as verified savings).")
    if open_ehs:
        notes.append(f"{len(open_ehs)} open EHS CAPA item(s) require follow-up.")
    if not notes:
        notes.append("Plant steady; zero carried-over cases.")

    fallback_summary = (
        f"Shift Handover {cur_sh} -> {next_sh} (Plant Readiness {score}%): "
        f"{len(open_cases)} unresolved case(s), {len(pending_mvs)} pending/rejected M&V item(s), "
        f"{len(open_ehs)} open EHS CAPA item(s). "
        + (f"Top priority: {unresolved_payload[0]['case_code']} ({unresolved_payload[0]['next_action']})." if unresolved_payload else "No open incidents.")
    )
    nar = domo_client.generate_advisory_text(
        purpose="Shift handover draft",
        system_prompt="Draft a concise shift handover note from these authoritative synthetic facts. Keep unresolved items, owners, and next actions clear.",
        evidence_context={
            "from_shift": cur_sh,
            "to_shift": next_sh,
            "readiness_score": score,
            "unresolved_cases": unresolved_payload[:5],
            "pending_mv": mv_payload[:5],
            "open_ehs": ehs_payload[:5],
        },
        fallback_text=fallback_summary,
    )

    ho_cnt = len(db.scalars(select(ShiftHandover.id)).all()) + 1
    ho = ShiftHandover(
        id=str(uuid.uuid4()),
        handover_code=f"HO-{100 + ho_cnt}",
        plant_id=plant_id,
        from_shift=cur_sh,
        to_shift=next_sh,
        prepared_by_role=actor.role,
        prepared_by_name=actor.actor_name,
        unresolved_cases=unresolved_payload,
        pending_mv_records=mv_payload,
        open_ehs_items=ehs_payload,
        readiness_score=score,
        readiness_notes=notes,
        draft_summary=nar.text,
        summary_source=nar.source,
        created_at_utc=ensure_utc(now_utc),
    )
    db.add(ho)
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="handover",
        message=f"Generated {ho.handover_code} ({cur_sh} -> {next_sh}), readiness {score}%.",
        at_utc=now_utc,
    )
    db.commit()
    live_bus.publish("handover_generated", {"handover_code": ho.handover_code, "readiness": score})
    return ho
