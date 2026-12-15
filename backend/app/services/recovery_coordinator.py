from __future__ import annotations

import hashlib
import json
import struct
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case as sa_case, desc, func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import ActorContext, assert_can_approve, assert_can_execute
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import SessionLocal, set_plant_scope
from app.schemas.api import ValidatedRecommendation, WorkforceChangeEventRequest
from app.models import (
    ActionCommitment,
    AgentFinding,
    Alarm,
    AppUser,
    ApprovalRecord,
    AuditEvent,
    CaseEvent,
    CaseImpactEntry,
    EhsIncident,
    Employee,
    EmployeeSkill,
    EnergyBaselineMv,
    EvidenceRef,
    IncidentCase,
    IdentityPlantEntitlement,
    Notification,
    NotificationDelivery,
    PlantNotificationRoute,
    ScheduledJob,
    Plant,
    ProductionLine,
    Shift,
    ShiftHandover,
    SourceEvent,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
    Vendor,
    VerificationRecord,
    RecoveryVerificationWindow,
    WorkAction,
    WorkforceAbsenceRecord,
    WorkforceAttritionRecord,
    Zone,
)
from app.services.agents.ehs_agent import create_human_reported_ehs_incident, verify_ehs_clearance
from app.services.agents.energy_agent import (
    assess_idle_load_with_boundary,
    create_pending_mv_record,
)
from app.services.agents.production_context import (
    assess_production_context,
    verify_production_recovery,
)
from app.services.agents.utilities_agent import evaluate_sensor_event, verify_equipment_recovery
from app.services.agents.workforce_agent import (
    assess_vendor_capacity_impact,
    assess_workforce_staffing_risk,
    current_shift_for_time,
    evaluate_workforce_candidates,
    recalculate_affected_coverage,
    asset_skill_requirement,
    canonical_skill_code,
    verify_workforce_coverage_recovery,
)
from app.services.config_service import (
    MissingPlantConfiguration,
    PRIORITY_WEIGHT_KEYS,
    current_tariff_rate,
    get_action_policy,
    get_num_config,
    get_plant,
    get_threshold_map,
    next_prefixed_code,
)
from app.services.audit_chain import GENESIS_HASH, calculate_event_hash
from app.services.agent_observability import record_agent_run, record_failed_agent_run_isolated
from app.llm import llm_gateway
from app.services.event_bus import live_bus
from app.services.impact_ledger import recalculate_case_impact_ledger
from app.services.data_readiness import LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS
from app.services.recovery_windows import assess_recovery_history
from app.services.recovery_option_ranker import build_recovery_option_plan
from app.services.confidence import derive_confidence

AGENT_TOOLS_POLICY = {
    "auto_allowed_digital": [
        "open_or_correlate_case",
        "notify_owner",
        "record_evidence",
        "create_pending_mv_record",
        "schedule_recheck",
        "tag_data_quality",
    ],
    "human_approval_required": [
        "equipment_isolation",
        "overtime",
        "schedule_change",
        "reassignment",
        "repair_execution",
        "ehs_hazard_clearance",
        "vendor_dispatch",
    ],
}


def _route_relevant_agents(domain: str, event_type: str, line_ids: list[str], is_critical: bool) -> list[str]:
    """Select domain assessors explicitly; persistence, policy, and timing belong to PostgreSQL services."""
    agents: list[str] = []
    if domain == "utilities":
        agents.append("utilities")
        if line_ids:
            agents.append("energy")
        agents.append("workforce")
    elif domain == "energy":
        agents.append("energy")
        if event_type in {"ENERGY_AIR_LEAK", "ENERGY_PF", "air_leak_repair", "pf_correction"}:
            agents.append("utilities")
            agents.append("workforce")
        elif event_type in {"ENERGY_TOU_SHIFT", "tou_shift"}:
            agents.append("workforce")
    elif domain == "workforce":
        agents.append("workforce")
        if event_type == "WORKFORCE_TOU_REVIEW":
            agents.append("energy")
    elif domain == "ehs":
        agents.append("ehs")
        if is_critical or event_type == "SAFETY_EMERGENCY":
            agents.append("workforce")
    return agents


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
    actor_issuer: str | None = None,
    actor_subject: str | None = None,
    kind: str,
    message: str,
    case_id: str | None = None,
    details: dict[str, Any] | None = None,
    at_utc: datetime | None = None,
) -> AuditEvent:
    _acquire_xact_lock(db, "audit_chain", plant_id)
    previous_hash = db.scalar(
        select(AuditEvent.event_hash)
        .where(AuditEvent.plant_id == plant_id)
        .order_by(desc(AuditEvent.id))
        .limit(1)
    ) or GENESIS_HASH
    aud = AuditEvent(
        plant_id=plant_id,
        case_id=case_id,
        actor_role=actor_role,
        actor_name=actor_name,
        actor_issuer=actor_issuer,
        actor_subject=actor_subject,
        kind=kind,
        message=message,
        details=details or {},
        created_at_utc=ensure_utc(at_utc or utcnow()),
        previous_hash=previous_hash,
    )
    db.add(aud)
    db.flush()
    aud.event_hash = calculate_event_hash(aud)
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
    ev = EvidenceRef(
        id=str(uuid.uuid4()),
        evidence_code=next_prefixed_code(db, "EVD-"),
        case_id=case_id,
        evidence_type=evidence_type,
        source=source,
        description=description,
        unit=unit,
        quality_flag=quality_flag,
        payload=payload or {},
        captured_at_utc=ensure_utc(at_utc or utcnow()),
        is_synthetic=bool(
            (case := db.get(IncidentCase, case_id))
            and (plant := db.get(Plant, case.plant_id))
            and plant.is_synthetic
        ),
    )
    db.add(ev)
    db.flush()
    return ev


def _acquire_xact_lock(db: Session, namespace: str, key: str) -> None:
    """Acquire a deterministic PostgreSQL transaction-level advisory lock to serialize query-then-insert paths."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    digest = hashlib.sha256(f"{namespace}:{key}".encode("utf-8")).digest()
    ns_i32, key_i32 = struct.unpack(">ii", digest[:8])
    db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :k)"),
        {"ns": ns_i32, "k": key_i32},
    )


def _next_case_code(db: Session) -> str:
    return next_prefixed_code(db, "CS-")


def _next_action_code(db: Session) -> str:
    return next_prefixed_code(db, "ACT-")


def _owner_name_for_role(db: Session, role: str, plant_id: str) -> str:
    user = db.scalar(select(AppUser).where(AppUser.plant_id == plant_id, AppUser.role == role))
    return user.name if user else role


class EventKeyConflict(ValueError):
    """The event key is already bound to a different request."""


def source_payload_hash(payload: dict[str, Any]) -> str:
    canonical = {k: v for k, v in payload.items() if k != "server_received_at_utc"}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def find_claimed_source_event(db: Session, plant_id: str, domain: str, key: str) -> SourceEvent | None:
    return db.scalar(select(SourceEvent).where(
        SourceEvent.plant_id == plant_id,
        SourceEvent.source_domain == domain,
        SourceEvent.idempotency_key == key,
        SourceEvent.claims_idempotency_key.is_(True),
    ))


def replay_source_result(event: SourceEvent) -> dict[str, Any]:
    return {
        "status": "suppressed_duplicate", "duplicate_of": event.id,
        "case_id": event.case_id, "original_result": event.result_payload,
    }


def _check_idempotency_and_record_source(
    db: Session,
    *,
    plant_id: str,
    idempotency_key: str,
    source_domain: str,
    event_type: str,
    asset_id: str | None,
    line_id: str | None,
    zone_id: str | None,
    employee_id: str | None,
    now_utc: datetime,
    config_version: int,
    payload: dict[str, Any],
    root_event_id: str | None = None,
) -> tuple[SourceEvent | None, dict[str, Any] | None]:
    """Shared idempotent SourceEvent gate across all four domains."""
    payload_hash = source_payload_hash(payload)
    source_id = str(payload.get("source_id") or payload.get("source_system") or source_domain)[:120]
    source_sequence = payload.get("source_sequence")
    received_at = payload.get("server_received_at_utc")
    received_at_utc = ensure_utc(datetime.fromisoformat(received_at)) if received_at else utcnow()
    plant = db.get(Plant, plant_id)
    is_synthetic = bool(payload.get("is_synthetic", plant.is_synthetic if plant else True))
    _acquire_xact_lock(db, "source_event", f"{plant_id}:{source_domain}:{idempotency_key}")
    if source_sequence is not None:
        _acquire_xact_lock(db, "source_stream", f"{plant_id}:{source_domain}:{source_id}")
    dup = find_claimed_source_event(db, plant_id, source_domain, idempotency_key)
    if dup:
        if dup.payload_hash == payload_hash:
            return None, replay_source_result(dup)
        log_audit(
            db, plant_id=plant_id, actor_role="Correlation Bus", actor_name="Dedupe Guard",
            kind="source_key_conflict", case_id=dup.case_id, at_utc=received_at_utc,
            message=f"Conflicting payload for existing {source_domain} source key.",
            details={"source_event_id": dup.id, "payload_hash": payload_hash},
        )
        db.commit()
        raise EventKeyConflict("Source key already exists with a different payload.")

    if source_sequence is not None:
        latest_stream_event = db.scalar(
            select(SourceEvent)
            .where(
                SourceEvent.plant_id == plant_id,
                SourceEvent.source_domain == source_domain,
                SourceEvent.source_id == source_id,
                SourceEvent.dedupe_status == "accepted",
                SourceEvent.source_sequence.is_not(None),
            )
            .order_by(desc(SourceEvent.source_sequence), desc(SourceEvent.received_at_utc))
            .limit(1)
        )
        rejection_status = None
        rejection_reason = None
        if latest_stream_event and source_sequence == latest_stream_event.source_sequence:
            rejection_status = "suppressed_duplicate" if payload_hash == latest_stream_event.payload_hash else "sequence_conflict"
            rejection_reason = (
                "Source sequence replayed with the same payload."
                if rejection_status == "suppressed_duplicate"
                else "Source sequence was reused with a different payload."
            )
        elif latest_stream_event and source_sequence < latest_stream_event.source_sequence:
            rejection_status = "stale_sequence"
            rejection_reason = f"Source sequence {source_sequence} is older than accepted sequence {latest_stream_event.source_sequence}."
        if rejection_status:
            rejected = SourceEvent(
                id=str(uuid.uuid4()),
                plant_id=plant_id,
                idempotency_key=idempotency_key,
                source_domain=source_domain,
                event_type=event_type,
                asset_id=asset_id,
                line_id=line_id,
                zone_id=zone_id,
                employee_id=employee_id,
                source_id=source_id,
                source_sequence=source_sequence,
                schema_version=int(payload.get("schema_version", 1)),
                payload_hash=payload_hash,
                received_at_utc=received_at_utc,
                root_event_id=latest_stream_event.root_event_id if latest_stream_event else None,
                parent_event_id=latest_stream_event.id if latest_stream_event else None,
                hop_count=0,
                occurred_at_utc=ensure_utc(now_utc),
                quality_status="rejected",
                dedupe_status=rejection_status,
                dedupe_of_event_id=latest_stream_event.id if rejection_status == "suppressed_duplicate" and latest_stream_event else None,
                case_id=latest_stream_event.case_id if latest_stream_event else None,
                payload={**payload, "rejection_reason": rejection_reason},
                config_version=config_version,
                is_synthetic=is_synthetic,
            )
            db.add(rejected)
            log_audit(
                db,
                plant_id=plant_id,
                actor_role="Correlation Bus",
                actor_name="Source Sequence Guard",
                kind="source_sequence_rejected",
                case_id=rejected.case_id,
                message=f"{source_domain} source '{source_id}' sequence {source_sequence} was quarantined: {rejection_reason}",
                at_utc=now_utc,
            )
            live_bus.emit_durable(
                db,
                event_type="source_sequence_rejected",
                data={
                    "plant_id": plant_id,
                    "source_id": source_id,
                    "source_domain": source_domain,
                    "source_sequence": source_sequence,
                    "status": rejection_status,
                    "reason": rejection_reason,
                },
                plant_id=plant_id,
                case_id=rejected.case_id,
                source_event_id=rejected.id,
            )
            db.commit()
            return None, {
                "status": rejection_status,
                "source_sequence": source_sequence,
                "latest_sequence": latest_stream_event.source_sequence if latest_stream_event else None,
                "reason": rejection_reason,
                "case_id": rejected.case_id,
            }

    src_ev = SourceEvent(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        idempotency_key=idempotency_key,
        source_domain=source_domain,
        event_type=event_type,
        asset_id=asset_id,
        line_id=line_id,
        zone_id=zone_id,
        employee_id=employee_id,
        source_id=source_id,
        source_sequence=source_sequence,
        schema_version=int(payload.get("schema_version", 1)),
        payload_hash=payload_hash,
        received_at_utc=received_at_utc,
        root_event_id=root_event_id,
        hop_count=0,
        occurred_at_utc=ensure_utc(now_utc),
        quality_status="good",
        dedupe_status="accepted",
        claims_idempotency_key=True,
        payload=payload,
        config_version=config_version,
        is_synthetic=is_synthetic,
    )
    if not src_ev.root_event_id:
        src_ev.root_event_id = src_ev.id
    db.add(src_ev)
    db.flush()
    return src_ev, None


def compute_priority_rank(
    plant: Plant,
    *,
    safety_critical: bool,
    severity: str,
    stopped_lines_count: int,
    output_loss_uph: float,
    max_urgency_weight: float,
    est_downtime_min: int,
    est_cost_exposure: float | None,
    confidence: float | None,
    sources: list[str],
) -> tuple[float, str, dict[str, Any]]:
    """
    Deterministic incident ranking using configured weights:
    safety, production_impact, order_urgency, downtime, cost, confidence.
    """
    if not plant.is_synthetic and any(key not in (plant.priority_weights or {}) for key in PRIORITY_WEIGHT_KEYS):
        raise MissingPlantConfiguration(plant.id, "priority_weights")
    w = plant.priority_weights or {
        "safety": 0.25,
        "production_impact": 0.25,
        "order_urgency": 0.18,
        "downtime": 0.14,
        "cost": 0.10,
        "confidence": 0.08,
    }
    sym = plant.currency_symbol or "₹"
    sev_score = {"Critical": 100.0, "High": 78.0, "Medium": 52.0, "Low": 25.0}.get(severity, 50.0)
    safety_sub = 100.0 if safety_critical else sev_score * 0.75
    prod_sub = min(100.0, stopped_lines_count * 30.0 + (output_loss_uph / 250.0) * 40.0)
    urgency_sub = min(100.0, (max_urgency_weight / 1.8) * 100.0)
    down_sub = min(100.0, (est_downtime_min / 60.0) * 100.0)
    # Normalize exposure against plant-local overtime capacity instead of assuming a currency.
    cost_ref = max(1.0, (plant.overtime_hourly_rate or 1.0) * 200.0)
    cost_sub = min(100.0, (est_cost_exposure / cost_ref) * 100.0) if est_cost_exposure is not None else 0.0
    conf_sub = round(max(0.0, min(1.0, confidence or 0.0)) * 100.0, 1)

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
                "reason": f"Est. exposure {sym}{est_cost_exposure:,.0f}" if est_cost_exposure is not None else "Cost exposure unavailable",
            },
            {
                "factor": "Signal confidence",
                "weight": w.get("confidence", 0.08),
                "raw_score": round(conf_sub, 1),
                "weighted": round(w.get("confidence", 0.08) * conf_sub, 1),
                "reason": (
                    "Confidence unavailable"
                    if confidence is None else f"{conf_sub:.0f}% deterministic confidence score"
                ),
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
    now_utc: datetime,
    corr_window_s: int,
    is_synthetic: bool,
    source_domain: str | None = None,
    zone_id: str | None = None,
    exact_zone_only: bool = False,
) -> tuple[IncidentCase | None, str]:
    # Serialize concurrent case lookup/creation per plant so simultaneous bursts correlate cleanly
    _acquire_xact_lock(db, "case_correlate", plant_id)
    event_at = ensure_utc(now_utc)
    window = timedelta(seconds=corr_window_s)
    last_activity = func.coalesce(IncidentCase.last_event_at_utc, IncidentCase.opened_at_utc)
    open_cases = db.scalars(
        select(IncidentCase)
        .where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.status != "Closed",
            IncidentCase.is_synthetic == is_synthetic,
            IncidentCase.opened_at_utc <= event_at,
            last_activity.between(event_at - window, event_at + window),
        )
        .order_by(desc(last_activity), IncidentCase.id)
        .with_for_update()
    ).all()

    case_source_domains: dict[str, set[str]] = {}
    case_ids = [case.id for case in open_cases]
    if case_ids:
        source_rows = db.execute(
            select(SourceEvent.case_id, SourceEvent.source_domain).where(
                SourceEvent.case_id.in_(case_ids),
                SourceEvent.plant_id == plant_id,
                SourceEvent.is_synthetic == is_synthetic,
                SourceEvent.quality_status == "good",
                SourceEvent.occurred_at_utc.between(event_at - window, event_at + window),
                SourceEvent.dedupe_status == "accepted",
            )
        ).all()
        for case_id, domain in source_rows:
            if case_id and domain:
                case_source_domains.setdefault(case_id, set()).add(domain)

    related_line_domains = {
        frozenset({"utilities", "energy"}),
        frozenset({"utilities", "workforce"}),
        frozenset({"energy", "workforce"}),
    }
    matches: list[tuple[int, IncidentCase, str]] = []

    for c in open_cases:
        known_zones = set(c.affected_zones or [])
        shared_lines = [line for line in line_ids if line in (c.affected_lines or [])]
        shared_asset = bool(asset_id and asset_id in (c.affected_assets or []))
        zone_conflicts = bool(
            zone_id and known_zones and zone_id not in known_zones
            and (exact_zone_only or (not shared_asset and not shared_lines))
        )
        if not exact_zone_only and shared_asset and not zone_conflicts:
            matches.append((3, c, f"Same plant asset '{asset_id}' within {corr_window_s}s correlation window"))
            continue
        if zone_id and zone_id in known_zones:
            matches.append((2, c, f"Same plant zone '{zone_id}' within {corr_window_s}s correlation window"))
            continue
        if exact_zone_only:
            continue

        if not shared_lines or zone_conflicts or source_domain not in {"utilities", "energy", "workforce"}:
            continue
        prior_domains = case_source_domains.get(c.id, set())
        compatible_domains = source_domain in prior_domains or any(
            frozenset({source_domain, prior_domain}) in related_line_domains
            for prior_domain in prior_domains
        )
        if compatible_domains and "ehs" not in prior_domains:
            matches.append((1, c, f"Shared plant line(s) {shared_lines} with related source-domain context within {corr_window_s}s window"))

    if matches:
        # Prefer the strongest physical relationship, then the case with the most recent accepted evidence.
        matches.sort(key=lambda item: (item[0], ensure_utc(item[1].last_event_at_utc or item[1].opened_at_utc)), reverse=True)
        _score, matched_case, reason = matches[0]
        return matched_case, reason
    return None, "No open case matched asset, zone, or compatible line/domain evidence within window"


def _link_case_source_event(case: IncidentCase, event: SourceEvent) -> None:
    if case.plant_id != event.plant_id or case.is_synthetic != event.is_synthetic:
        raise ValueError("Case and source event must share plant and data provenance.")
    event.case_id = case.id
    if event.dedupe_status != "accepted" or event.quality_status != "good":
        return
    observed = ensure_utc(event.occurred_at_utc)
    if case.last_event_at_utc is None or observed > ensure_utc(case.last_event_at_utc):
        case.last_event_at_utc = observed


def _find_recent_closed_case_for_asset(db: Session, *, event: SourceEvent, tmap) -> str | None:
    if not event.asset_id:
        return None
    # Use the triggering asset, rather than downstream assets listed on a case.
    prior_ids = select(SourceEvent.case_id).where(
        SourceEvent.plant_id == event.plant_id, SourceEvent.is_synthetic == event.is_synthetic,
        SourceEvent.asset_id == event.asset_id, SourceEvent.dedupe_status == "accepted",
        SourceEvent.quality_status == "good",
    )
    closed = db.scalar(select(IncidentCase).where(
        IncidentCase.id.in_(prior_ids), IncidentCase.plant_id == event.plant_id,
        IncidentCase.is_synthetic == event.is_synthetic, IncidentCase.status == "Closed",
        IncidentCase.closed_at_utc <= event.occurred_at_utc,
    ).order_by(desc(IncidentCase.closed_at_utc), IncidentCase.id).limit(1))
    if closed is None or closed.closed_at_utc is None:
        return None
    seconds = get_num_config(tmap, "reopen_window", 86400)
    return closed.id if ensure_utc(event.occurred_at_utc) - ensure_utc(closed.closed_at_utc) <= timedelta(seconds=seconds) else None


def _emit_owner_notification_once(
    db: Session,
    *,
    plant_id: str,
    case_id: str | None,
    target_roles: list[str],
    severity: str,
    subject: str,
    body: str,
    now_utc: datetime,
) -> bool:
    """Create notification only if an identical subject for this case hasn't already been sent. Returns True if created."""
    _acquire_xact_lock(db, "notification", f"{plant_id}:{case_id}:{subject}")
    existing_query = select(Notification).where(Notification.plant_id == plant_id, Notification.subject == subject)
    existing_query = existing_query.where(Notification.case_id.is_(None)) if case_id is None else existing_query.where(Notification.case_id == case_id)
    existing = db.scalar(existing_query)
    if existing:
        return False
    case = db.get(IncidentCase, case_id) if case_id else None
    route = db.get(PlantNotificationRoute, plant_id)
    external_enabled = bool(route and route.enabled and get_settings().enable_external_notifications)
    notification = Notification(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        case_id=case_id,
        target_roles=target_roles,
        severity=severity,
        subject=subject,
        body=body,
        channel=(
            "In-app + Teams delivery queued"
            if external_enabled
            else "In-app notification (synthetic)"
            if case and case.is_synthetic
            else "In-app only"
        ),
        created_at_utc=ensure_utc(now_utc),
    )
    db.add(notification)
    if external_enabled:
        db.flush()
        db.add(
            NotificationDelivery(
                id=str(uuid.uuid4()),
                notification_id=notification.id,
                plant_id=plant_id,
                provider="teams",
                status="queued",
                attempt_count=0,
                created_at_utc=ensure_utc(now_utc),
            )
        )
    return True


def _validate_recommendations(raw_recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate structured recommendations and enforce backend approval/allow-list policy invariants."""
    allowed_restricted = set(AGENT_TOOLS_POLICY["human_approval_required"])
    validated: list[dict[str, Any]] = []
    for raw in raw_recs:
        rec = ValidatedRecommendation.model_validate(raw)
        if rec.approval_required:
            if rec.allowed_auto_action:
                raise ValueError(f"Recommendation '{rec.id}' requires human approval and cannot auto-execute.")
            if rec.restricted_action_type and rec.restricted_action_type not in allowed_restricted:
                raise ValueError(f"Unknown restricted_action_type '{rec.restricted_action_type}' on '{rec.id}'.")
        validated.append(rec.model_dump())
    return validated


def _roster_import_is_current(db: Session, plant: Plant, max_age_seconds: float) -> bool:
    if plant.is_synthetic:
        return True
    if max_age_seconds <= 0:
        return False
    imported_at = db.scalar(
        select(func.max(AuditEvent.created_at_utc)).where(
            AuditEvent.plant_id == plant.id,
            AuditEvent.kind == "workforce_roster_import",
        )
    )
    return imported_at is not None and (
        0 <= (ensure_utc(utcnow()) - ensure_utc(imported_at)).total_seconds() <= max_age_seconds
    )


def _rank_and_persist_case_recovery_plan(
    db: Session, *, case: IncidentCase, now_utc: datetime, source_event_id: str | None = None,
) -> dict[str, Any]:
    """Persist deterministic comparison provenance in the existing case JSON record."""
    plan = build_recovery_option_plan(db, case=case, now_utc=now_utc)
    impact = dict(case.business_impact or {})
    history = list(impact.get("recovery_option_plan_history") or [])
    previous_plan = impact.get("recovery_option_plan")
    if previous_plan and previous_plan.get("plan_id") != plan.get("plan_id"):
        history.append(previous_plan)
    impact["recovery_option_plan_history"] = history[-10:]
    impact["recovery_option_plan"] = plan
    case.business_impact = impact
    log_audit(
        db,
        plant_id=case.plant_id,
        case_id=case.id,
        actor_role="Recovery Coordinator",
        actor_name="Deterministic Recovery Option Ranker",
        kind="recovery_options_ranked",
        message=f"Ranked recovery options for {case.case_code}: {len(plan['ranked_options'])} feasible, {len(plan['blocked_options'])} blocked.",
        details={
            "plan_id": plan["plan_id"],
            "ranker_version": plan["ranker_version"],
            "source_event_id": source_event_id,
            "recommended_option_id": plan["recommended_option_id"],
            "ranked_option_ids": [row["option_id"] for row in plan["ranked_options"]],
            "blocked_option_ids": [row["option_id"] for row in plan["blocked_options"]],
        },
        at_utc=now_utc,
    )
    return plan


def execute_allowed_digital_tool(
    db: Session,
    *,
    tool_name: str,
    plant_id: str,
    case: IncidentCase | None,
    actor: ActorContext,
    now_utc: datetime,
    recommendation_id: str | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Execute ONLY explicitly allow-listed, low-risk, reversible digital tools.
    Blocks physical control, restricted operational actions, and unimplemented tools.
    Marks auto_executed=True and logs AuditEvent ONLY when the side effect executes.
    """
    if tool_name not in AGENT_TOOLS_POLICY["auto_allowed_digital"]:
        raise ValueError(
            f"Tool '{tool_name}' is not in auto_allowed_digital policy and cannot execute automatically."
        )
    if case is None or case.plant_id != plant_id:
        raise ValueError(f"Tool '{tool_name}' requires a valid case in plant '{plant_id}'.")
    from app.agentic.autonomy import is_execution_halted

    halted, halt_reason = is_execution_halted(db, plant_id=plant_id, domain=case.primary_domain, action_kind=tool_name)
    if halted:
        raise ValueError(f"Digital tool '{tool_name}' halted by safety kill switch: {halt_reason}")
    policy = get_action_policy(db, plant_id, tool_name)
    if policy is None or policy.tier != 0:
        raise ValueError(f"Automatic execution of '{tool_name}' is disabled by the current plant action policy.")

    p = params or {}
    executed = False

    if tool_name == "notify_owner":
        executed = _emit_owner_notification_once(
            db,
            plant_id=plant_id,
            case_id=case.id,
            target_roles=p.get("target_roles") or [case.owner_role],
            severity=p.get("severity") or "warn",
            subject=p["subject"],
            body=p["body"],
            now_utc=now_utc,
        )
    elif tool_name == "create_pending_mv_record":
        existing_mv = db.scalar(
            select(EnergyBaselineMv).where(
                EnergyBaselineMv.case_id == case.id,
                EnergyBaselineMv.line_id == p.get("line_id"),
                EnergyBaselineMv.asset_id == p.get("asset_id"),
                EnergyBaselineMv.measure_type == p["measure_type"],
            )
        )
        if not existing_mv:
            create_pending_mv_record(
                db,
                case_id=case.id,
                line_id=p.get("line_id"),
                asset_id=p.get("asset_id"),
                measure_type=p["measure_type"],
                est_kwh=float(p["est_kwh"]) if p.get("est_kwh") is not None else None,
                est_cost=float(p["est_cost"]) if p.get("est_cost") is not None else None,
                now_utc=now_utc,
                plant_id=plant_id,
            )
            executed = True
    elif tool_name == "schedule_recheck":
        kind = p.get("action_kind", "prod_restart_check")
        line_val = p.get("line_id")
        asset_val = p.get("asset_id")
        pre_existing = db.scalar(
            select(WorkAction.id).where(
                WorkAction.case_id == case.id,
                WorkAction.action_kind == kind,
                WorkAction.recommendation_id == recommendation_id,
                WorkAction.line_id == line_val,
                WorkAction.asset_id == asset_val,
                WorkAction.status.notin_(["Superseded", "Failed"]),
            )
        )
        if not pre_existing:
            recheck_action = _create_work_action_once(
                db,
                case_id=case.id,
                domain=p.get("domain", "utilities"),
                action_kind=kind,
                title=p["title"],
                description=p["description"],
                line_id=line_val,
                asset_id=asset_val,
                owner_role=p.get("owner_role", "Production Line Supervisor"),
                owner_name=p.get("owner_name", _owner_name_for_role(db, p.get("owner_role", "Production Line Supervisor"), plant_id)),
                requires_approval=False,
                restricted_action_type=None,
                recommendation_id=recommendation_id,
                expected_benefit=p.get("expected_benefit"),
                risks_constraints="Reversible digital follow-up check only; no equipment writes",
                confidence=derive_confidence(
                    [{"measured": bool(p.get("evidence_ids")), "quality": "good" if p.get("evidence_ids") else "unknown"}],
                    is_synthetic=case.is_synthetic,
                )[0],
                status="Assigned",
                auto_executed=True,
                due_utc=ensure_utc(now_utc) + timedelta(minutes=15),
                requester_issuer=actor.issuer,
                requester_subject=actor.subject,
                now_utc=now_utc,
            )
            job_key = f"recheck:{case.id}:{recheck_action.id}"
            if not db.scalar(select(ScheduledJob.id).where(ScheduledJob.plant_id == plant_id, ScheduledJob.dedupe_key == job_key)):
                db.add(
                    ScheduledJob(
                        id=str(uuid.uuid4()),
                        plant_id=plant_id,
                        case_id=case.id,
                        work_action_id=recheck_action.id,
                        job_type="recovery_recheck",
                        dedupe_key=job_key,
                        status="queued",
                        run_at_utc=ensure_utc(now_utc) + timedelta(minutes=15),
                        payload={"line_id": line_val, "asset_id": asset_val, "action_kind": kind},
                        attempts=0,
                        max_attempts=5,
                        created_at_utc=ensure_utc(now_utc),
                    )
                )
            executed = True
    else:
        raise ValueError(f"Digital tool '{tool_name}' is not supported by the automatic dispatcher.")

    if not executed:
        return {"tool": tool_name, "auto_executed": False, "idempotent_replay": True, "recommendation_id": recommendation_id}

    log_audit(
        db,
        plant_id=plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="digital_tool_auto",
        message=f"Executed allow-listed digital tool '{tool_name}' (rec={recommendation_id or 'none'}).",
        at_utc=now_utc,
    )
    return {"tool": tool_name, "auto_executed": True, "idempotent_replay": False, "recommendation_id": recommendation_id}


def _create_work_action_once(
    db: Session,
    *,
    case_id: str,
    domain: str,
    action_kind: str,
    title: str,
    description: str,
    owner_role: str,
    owner_name: str,
    requires_approval: bool,
    restricted_action_type: str | None,
    now_utc: datetime,
    asset_id: str | None = None,
    line_id: str | None = None,
    employee_id: str | None = None,
    requester_issuer: str | None = None,
    requester_subject: str | None = None,
    recommendation_id: str | None = None,
    expected_benefit: str | None = None,
    risks_constraints: str | None = None,
    confidence: float | None = 0.9,
    status: str = "Pending Approval",
    auto_executed: bool = False,
    due_utc: datetime | None = None,
    required_skill_code: str | None = None,
    requires_loto: bool | None = None,
) -> WorkAction:
    """Create a WorkAction idempotently using full target scope so distinct actions never collide."""
    case = db.get(IncidentCase, case_id)
    _acquire_xact_lock(
        db,
        "work_action",
        f"{case_id}:{action_kind}:{recommendation_id or ''}:{asset_id or ''}:{line_id or ''}:{employee_id or ''}",
    )
    existing = db.scalar(
        select(WorkAction).where(
            WorkAction.case_id == case_id,
            WorkAction.action_kind == action_kind,
            WorkAction.recommendation_id == recommendation_id,
            WorkAction.asset_id == asset_id,
            WorkAction.line_id == line_id,
            WorkAction.employee_id == employee_id,
            WorkAction.status.notin_(["Superseded", "Failed"]),
        )
    )
    if existing:
        return existing

    act = WorkAction(
        id=str(uuid.uuid4()),
        action_code=_next_action_code(db),
        case_id=case_id,
        domain=domain,
        action_kind=action_kind,
        title=title,
        description=description,
        asset_id=asset_id,
        line_id=line_id,
        employee_id=employee_id,
        required_skill_code=required_skill_code,
        requires_loto=requires_loto,
        owner_role=owner_role,
        owner_name=owner_name,
        requested_by_issuer=requester_issuer,
        requested_by_subject=requester_subject,
        assigned_executor_issuer=None,
        assigned_executor_subject=None,
        requires_approval=requires_approval,
        restricted_action_type=restricted_action_type,
        recommendation_id=recommendation_id,
        expected_benefit=expected_benefit,
        risks_constraints=risks_constraints,
        confidence=confidence if confidence is not None else 0.0,
        status=status,
        auto_executed=auto_executed,
        due_utc=ensure_utc(due_utc) if due_utc else None,
        created_at_utc=ensure_utc(now_utc),
        is_synthetic=case.is_synthetic if case else True,
    )
    if employee_id and domain != "workforce" and case and not case.is_synthetic:
        identity_rows = db.scalars(select(IdentityPlantEntitlement).where(
            IdentityPlantEntitlement.plant_id == case.plant_id,
            IdentityPlantEntitlement.employee_id == employee_id,
            IdentityPlantEntitlement.is_active.is_(True),
        )).all()
        if len(identity_rows) == 1:
            act.assigned_executor_issuer = identity_rows[0].issuer
            act.assigned_executor_subject = identity_rows[0].subject
    db.add(act)
    db.flush()
    db.add(
        ActionCommitment(
            id=str(uuid.uuid4()),
            case_id=case_id,
            work_action_id=act.id,
            owner_role=owner_role,
            owner_name=owner_name,
            requested_due_utc=act.due_utc,
            due_utc=act.due_utc,
            status="Requested",
            created_at_utc=ensure_utc(now_utc),
            updated_at_utc=ensure_utc(now_utc),
        )
    )
    return act


def _action_plan_snapshot_hash(
    action: WorkAction,
    *,
    exclude_evidence_ids: set[str] | None = None,
) -> str:
    snapshot: dict[str, Any] = {
        "action_id": action.id,
        "domain": action.domain,
        "action_kind": action.action_kind,
        "title": action.title,
        "description": action.description,
        "asset_id": action.asset_id,
        "line_id": action.line_id,
        "employee_id": action.employee_id,
        "owner_role": action.owner_role,
        "owner_name": action.owner_name,
        "restricted_action_type": action.restricted_action_type,
        "recommendation_id": action.recommendation_id,
        "expected_benefit": action.expected_benefit,
        "risks_constraints": action.risks_constraints,
        "due_utc": ensure_utc(action.due_utc).isoformat() if action.due_utc else None,
        "evidence_ids": [
            evidence_id for evidence_id in (action.evidence_ids or [])
            if evidence_id not in (exclude_evidence_ids or set())
        ],
    }
    # Preserve historic hashes when identity fields were not present on the original action.
    if action.requested_by_issuer is not None or action.requested_by_subject is not None:
        snapshot["requested_by_issuer"] = action.requested_by_issuer
        snapshot["requested_by_subject"] = action.requested_by_subject
    if action.assigned_executor_issuer is not None or action.assigned_executor_subject is not None:
        snapshot["assigned_executor_issuer"] = action.assigned_executor_issuer
        snapshot["assigned_executor_subject"] = action.assigned_executor_subject
    if action.required_skill_code is not None:
        snapshot["required_skill_code"] = action.required_skill_code
        snapshot["requires_loto"] = bool(action.requires_loto) if action.requires_loto is not None else False
    if action.depends_on_action_ids:
        snapshot["depends_on_action_ids"] = list(action.depends_on_action_ids)
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _create_approval_once(
    db: Session,
    *,
    case_id: str,
    plan_version: int,
    level: int,
    action_scope: str,
    restricted_action_type: str,
    required_roles: list[str],
    due_utc: datetime | None,
    now_utc: datetime,
    action_id: str | None = None,
) -> ApprovalRecord:
    """Create an approval tied to exactly one action and its immutable plan snapshot."""
    action = db.get(WorkAction, action_id) if action_id else db.scalar(
        select(WorkAction)
        .where(
            WorkAction.case_id == case_id,
            WorkAction.restricted_action_type == restricted_action_type,
            WorkAction.status == "Pending Approval",
        )
        .order_by(desc(WorkAction.created_at_utc))
    )
    if not action or action.case_id != case_id or action.restricted_action_type != restricted_action_type:
        raise ValueError(f"No pending work action found for restricted action '{restricted_action_type}'.")
    parent_case = db.get(IncidentCase, case_id)
    if parent_case is None:
        raise ValueError(f"Case '{case_id}' not found for approval request.")
    policy = get_action_policy(db, parent_case.plant_id, restricted_action_type)
    if not policy:
        raise ValueError(f"No current action policy exists for restricted action '{restricted_action_type}'.")
    if not policy.approver_roles:
        raise ValueError(f"Restricted action '{restricted_action_type}' has no configured approver roles.")
    required_roles = list(policy.approver_roles)
    if policy.tier < 2:
        raise ValueError(f"Restricted action '{restricted_action_type}' is configured below the required approval tier.")
    snapshot_hash = _action_plan_snapshot_hash(action)
    _acquire_xact_lock(
        db,
        "approval",
        f"{case_id}:{action.id}:{plan_version}:{level}:{restricted_action_type}:{action_scope}",
    )
    existing = db.scalar(
        select(ApprovalRecord).where(
            ApprovalRecord.case_id == case_id,
            ApprovalRecord.plan_version == plan_version,
            ApprovalRecord.level == level,
            ApprovalRecord.restricted_action_type == restricted_action_type,
            ApprovalRecord.action_scope == action_scope,
            ApprovalRecord.status.in_(["Pending", "Approved"]),
        )
    )
    if existing:
        if existing.status == "Pending" and not existing.plan_snapshot_hash:
            existing.action_id = action.id
            existing.plan_snapshot_hash = snapshot_hash
        if existing.status == "Pending" and policy and existing.policy_version is None:
            existing.policy_version = policy.version
        return existing

    appr = ApprovalRecord(
        id=str(uuid.uuid4()),
        case_id=case_id,
        action_id=action.id,
        plan_snapshot_hash=snapshot_hash,
        policy_version=policy.version if policy else None,
        plan_version=plan_version,
        level=level,
        action_scope=action_scope,
        restricted_action_type=restricted_action_type,
        required_roles=required_roles,
        status="Pending",
        due_utc=ensure_utc(due_utc) if due_utc else None,
        created_at_utc=ensure_utc(now_utc),
    )
    db.add(appr)
    db.flush()
    return appr


def _assert_live_action_assignee_eligible(
    db: Session,
    *,
    action: WorkAction,
    case: IncidentCase,
    now_utc: datetime,
) -> None:
    """Re-evaluate live roster, availability, skills, certifications, rest, and OT before authorization."""
    if case.is_synthetic or action.domain not in {"utilities", "workforce"}:
        return
    if not action.employee_id:
        if action.action_kind in {"wf_assign", "wf_replace"}:
            raise ValueError("A verified assignee is required before this action can be authorized.")
        return
    employee = db.get(Employee, action.employee_id)
    if not employee or employee.plant_id != case.plant_id or not employee.is_active:
        raise ValueError("Live action assignee is missing or inactive.")
    required_skill, need_loto = action.required_skill_code, action.requires_loto
    if action.asset_id:
        current_skill, current_loto = asset_skill_requirement(db, case.plant_id, action.asset_id)
        if required_skill is not None and (required_skill, need_loto) != (current_skill, current_loto):
            raise ValueError("Asset qualification requirements changed. Create a new action for approval.")
        required_skill, need_loto = current_skill, current_loto
    if not required_skill or need_loto is None:
        raise ValueError("The workforce requirement was not recorded on this action. Reassess the case.")
    eligible, _excluded = evaluate_workforce_candidates(
        db,
        required_skill=required_skill,
        target_shift=current_shift_for_time(db, now_utc, case.plant_id),
        target_line_id=action.line_id,
        need_loto=need_loto,
        case_id=case.id,
        request_type="ACTION_AUTHORIZATION_RECHECK",
        persist=False,
        plant_id=case.plant_id,
    )
    candidate = next((row for row in eligible if row.employee_id == employee.id), None)
    if not candidate:
        raise ValueError("Live action assignee no longer passes current roster, availability, skill, certification, rest, or overtime checks.")
    if action.domain == "workforce" and candidate.restricted_action_type != action.restricted_action_type:
        raise ValueError("Live workforce eligibility now requires a different restriction; revise and reapprove the action.")
    if action.domain == "utilities" and candidate.restricted_action_type:
        dependencies = db.scalars(select(WorkAction).where(
            WorkAction.id.in_(action.depends_on_action_ids or []),
            WorkAction.case_id == case.id,
            WorkAction.domain == "workforce",
            WorkAction.employee_id == employee.id,
            WorkAction.restricted_action_type == candidate.restricted_action_type,
        )).all() if action.depends_on_action_ids else []
        if not dependencies:
            raise ValueError("Current workforce eligibility requires an overtime or reassignment approval dependency that this action does not have.")


def _assert_live_safety_verdict(
    db: Session, *, action: WorkAction, case: IncidentCase, now_utc: datetime,
) -> None:
    if case.is_synthetic:
        return
    from app.agentic.safety_critic import critique_option

    recommendation = next(
        (row for row in (case.recommendations or []) if row.get("id") == action.recommendation_id), {},
    )
    verdict = critique_option(db, case=case, recommendation=recommendation, action=action, now_utc=now_utc)
    if verdict.status != "feasible":
        reasons = "; ".join(f"{issue.code}: {issue.message}" for issue in verdict.issues)
        raise ValueError(f"Safety review {verdict.status}. {reasons}")


def _enrich_case_narrative_background(
    *,
    case_id: str,
    plant_id: str,
    is_synthetic: bool,
    parent_run_id: str,
    source_event_id: str | None,
    evidence_context: dict[str, Any],
    fallback_narrative: str,
) -> None:
    """
    Execute optional Domo AI narration completely outside critical event ingestion and DB locks.
    Only updates narrative prose on success; deterministic rules/actions remain untouched.
    """
    started_utc = utcnow()
    nar = llm_gateway.generate_advisory_text(
        plant_id=plant_id,
        case_id=case_id,
        is_synthetic=is_synthetic,
        purpose="Incident plan wording",
        system_prompt="You are an advisory manufacturing operations assistant. Summarize only the provided evidence in 2-3 concise sentences. Do not invent numbers.",
        evidence_context=evidence_context,
        fallback_text=fallback_narrative,
    )
    has_model_error = bool(nar.fallback_used and nar.failure_category and nar.failure_category != "domo_not_configured")
    try:
        with SessionLocal() as nar_db:
            set_plant_scope(nar_db, plant_id)
            case = nar_db.get(IncidentCase, case_id)
            if not case or case.plant_id != plant_id:
                return
            if nar.source == "domo_ai":
                case.llm_narrative = {
                    "plan_wording": nar.text,
                    "source": nar.source,
                    "model_id": nar.model_id,
                    "enrichment_status": "enriched",
                }
            else:
                cur_nar = dict(case.llm_narrative or {})
                cur_nar["enrichment_status"] = "fallback_retained"
                case.llm_narrative = cur_nar
            record_agent_run(
                nar_db,
                plant_id=plant_id,
                agent_name="NarrativeAgent",
                trigger_kind="post_commit_narrative",
                started_at_utc=started_utc,
                ended_at_utc=utcnow(),
                status="partial" if has_model_error else "succeeded",
                parent_run_id=parent_run_id,
                source_event_id=source_event_id,
                case_id=case.id,
                decision_mode="model_advisory_with_fallback" if nar.source == "domo_ai" else "deterministic",
                model_used=(nar.source == "domo_ai"),
                model_provider=nar.model_provider,
                model_id=nar.model_id,
                model_version=nar.model_version,
                failure_category=nar.failure_category if has_model_error else None,
                retry_count=max(0, nar.attempts - 1),
                retry_or_fallback_outcome="deterministic_fallback_used" if nar.fallback_used else "model_succeeded",
                summary=f"Post-commit narrative via {nar.source} for {case.case_code}.",
            )
            nar_db.commit()
    except Exception:
        # Optional post-commit narration failure must never affect committed case durability
        pass


def _schedule_case_narrative_enrichment(
    *,
    case_id: str,
    plant_id: str,
    is_synthetic: bool,
    parent_run_id: str,
    source_event_id: str | None,
    evidence_context: dict[str, Any],
    fallback_narrative: str,
) -> None:
    if not get_settings().domo_configured:
        return
    threading.Thread(
        target=_enrich_case_narrative_background,
        kwargs={
            "case_id": case_id,
            "plant_id": plant_id,
            "is_synthetic": is_synthetic,
            "parent_run_id": parent_run_id,
            "source_event_id": source_event_id,
            "evidence_context": evidence_context,
            "fallback_narrative": fallback_narrative,
        },
        name=f"domo-narrative-{case_id[:8]}",
        daemon=True,
    ).start()


def process_utility_sensor_event(
    db: Session,
    *,
    sensor_id: str,
    idempotency_key: str,
    now_utc: datetime,
    actor: ActorContext,
    plant_id: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    root_event_id: str | None = None,
    parent_run_id: str | None = None,
) -> dict[str, Any]:
    """
    Event-driven pipeline for a plant utility telemetry event:
    1. Validate idempotency / dedupe window
    2. Validate timestamp & data quality
    3. Deterministic rule + persistence check
    4. Asset dependency + production/order context
    5. Selective deterministic domain routing
    6. Rank business impact, compare recovery options, open/update one persistent case, notify owner, gate restricted actions.
    """
    run_started_utc = utcnow()
    sensor = db.get(TagMapping, sensor_id)
    resolved_plant_id = plant_id or (sensor.plant_id if sensor else None)
    try:
        return _process_utility_sensor_event_core(
            db,
            sensor_id=sensor_id,
            idempotency_key=idempotency_key,
            now_utc=now_utc,
            actor=actor,
            plant_id=plant_id,
            source_metadata=source_metadata,
            telemetry=telemetry,
            root_event_id=root_event_id,
            parent_run_id=parent_run_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        if resolved_plant_id:
            record_failed_agent_run_isolated(
                plant_id=resolved_plant_id,
                agent_name="UtilitiesAgent",
                trigger_kind="utility_sensor_event",
                started_at_utc=run_started_utc,
                parent_run_id=parent_run_id,
                exc=exc,
                summary=f"Utility sensor event '{sensor_id}' failed before completion ({type(exc).__name__}).",
            )
        raise


def _process_utility_sensor_event_core(
    db: Session,
    *,
    sensor_id: str,
    idempotency_key: str,
    now_utc: datetime,
    actor: ActorContext,
    plant_id: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    root_event_id: str | None = None,
    parent_run_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> dict[str, Any]:
    sensor = db.get(TagMapping, sensor_id)
    if not sensor:
        raise ValueError(f"Unknown sensor '{sensor_id}'")
    resolved_plant_id = plant_id or sensor.plant_id
    if sensor.plant_id != resolved_plant_id:
        raise ValueError(f"Sensor '{sensor_id}' does not belong to plant '{resolved_plant_id}'")

    run_started_utc = run_started_utc or utcnow()
    plant = get_plant(db, resolved_plant_id)
    sym = plant.currency_symbol or "₹"
    tmap = get_threshold_map(db, resolved_plant_id)
    corr_s = int(get_num_config(tmap, "correlation_window", 1800.0))
    ack_sla_s = int(get_num_config(tmap, "sla_ownership_ack", 300.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    exec_sla_s = int(get_num_config(tmap, "sla_execution", 3600.0))

    # 1. Idempotency check
    src_ev, dup_resp = _check_idempotency_and_record_source(
        db,
        plant_id=resolved_plant_id,
        idempotency_key=idempotency_key,
        source_domain="utilities",
        event_type="UTILITY_SIGNAL_CHECK",
        asset_id=sensor.asset_id,
        line_id=None,
        zone_id=sensor.zone_id,
        employee_id=None,
        now_utc=now_utc,
        config_version=plant.config_version,
        payload={"sensor_id": sensor_id, **(source_metadata or {}), **({"telemetry": telemetry} if telemetry is not None else {})},
        root_event_id=root_event_id,
    )
    if dup_resp is not None or src_ev is None:
        return dup_resp or {"status": "suppressed_duplicate"}

    # 2 & 3. Quality + deterministic rule + persistence check
    if telemetry is not None:
        entry_time = ensure_utc(now_utc) - timedelta(seconds=len(telemetry["values"]) - 1 + telemetry["age_offset_s"])
        for offset, value in enumerate(telemetry["values"]):
            db.add(TelemetryReading(
                plant_id=resolved_plant_id, sensor_id=sensor_id, asset_id=sensor.asset_id,
                ts_utc=entry_time + timedelta(seconds=offset), value=value, unit=sensor.unit,
                quality_flag=telemetry["quality_flag"], source_system=src_ev.source_id,
                config_version=sensor.config_version, is_synthetic=src_ev.is_synthetic,
            ))
        db.flush()
    evaluation_time = now_utc if plant.is_synthetic else src_ev.received_at_utc
    ut_res = evaluate_sensor_event(db, sensor_id, evaluation_time, resolved_plant_id, observed_through=now_utc)
    src_ev.event_type = "UTILITY_FAULT" if ut_res.breach_confirmed else "UTILITY_SIGNAL_CHECK"
    src_ev.line_id = ut_res.affected_lines[0] if ut_res.affected_lines else None
    src_ev.quality_status = ut_res.quality_flag
    src_ev.payload = {
        "sensor_id": sensor_id,
        "value": ut_res.latest_value,
        "unit": ut_res.unit,
        "persistence": f"{ut_res.persistence_samples}/{ut_res.required_samples}",
    }

    if not ut_res.quality_ok:
        log_audit(
            db,
            plant_id=resolved_plant_id,
            actor_role="Utilities Agent",
            actor_name="Data Quality Gate",
            kind="data_quality",
            message=ut_res.quality_details or f"Invalid telemetry quality on {sensor_id}",
            at_utc=now_utc,
        )
        record_agent_run(
            db,
            plant_id=resolved_plant_id,
            agent_name="UtilitiesAgent",
            trigger_kind="utility_sensor_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            parent_run_id=parent_run_id,
            source_event_id=src_ev.id,
            decision_mode="deterministic",
            model_used=False,
            permitted_tools_used=["tag_data_quality"],
            failure_category=f"data_quality_{ut_res.quality_flag}",
            retry_or_fallback_outcome="quality_rejected_no_case",
            summary=f"Rejected {sensor_id}: {ut_res.quality_flag}.",
        )
        live_bus.emit_durable(
            db,
            event_type="data_quality_alert",
            data={"plant_id": resolved_plant_id, "sensor_id": sensor_id, "quality_flag": ut_res.quality_flag},
            plant_id=resolved_plant_id,
            source_event_id=src_ev.id,
        )
        result = {
            "status": "quality_rejected",
            "quality_flag": ut_res.quality_flag,
            "details": ut_res.quality_details,
            "case_id": None,
        }
        src_ev.result_payload = result
        db.commit()
        return result

    if not ut_res.breach_confirmed:
        record_agent_run(
            db,
            plant_id=resolved_plant_id,
            agent_name="UtilitiesAgent",
            trigger_kind="utility_sensor_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=parent_run_id,
            source_event_id=src_ev.id,
            decision_mode="deterministic",
            model_used=False,
            summary=f"Checked {sensor_id}; no confirmed breach ({ut_res.persistence_samples}/{ut_res.required_samples}).",
        )
        result = {
            "status": "normal_or_pending_persistence",
            "persistence": f"{ut_res.persistence_samples}/{ut_res.required_samples}",
            "case_id": None,
        }
        src_ev.result_payload = result
        db.commit()
        return result

    asset = db.get(UtilityAsset, sensor.asset_id)
    if asset:
        asset.state = "critical" if ut_res.is_critical else "warning"
    alarm = Alarm(
        id=next_prefixed_code(db, "ALM-"),
        plant_id=resolved_plant_id,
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
    prod = assess_production_context(db, ut_res.affected_lines, ut_res.is_critical, now_utc, resolved_plant_id)

    # 5. Selective agent routing
    relevant_agents = _route_relevant_agents(
        domain="utilities",
        event_type="UTILITY_FAULT",
        line_ids=ut_res.affected_lines,
        is_critical=ut_res.is_critical,
    )

    energy_assess = (
        assess_idle_load_with_boundary(db, ut_res.affected_lines, prod.estimated_downtime_min, now_utc, resolved_plant_id)
        if "energy" in relevant_agents and (plant.is_synthetic or not prod.unverified_line_ids)
        else None
    )

    shift_id = current_shift_for_time(db, now_utc, resolved_plant_id)
    req_skill, need_loto = asset_skill_requirement(db, resolved_plant_id, sensor.asset_id)
    eligible_cands, excluded_cands = (
        evaluate_workforce_candidates(
            db,
            required_skill=req_skill,
            target_shift=shift_id,
            target_line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
            need_loto=need_loto,
            case_id=None,
            request_type="MAINT_CREW_REQUIRED",
            persist=False,
            plant_id=resolved_plant_id,
        )
        if "workforce" in relevant_agents
        else ([], [])
    )

    # 6. Correlate or open ONE persistent IncidentCase
    existing_case, corr_reason = _find_correlatable_case(
        db,
        plant_id=resolved_plant_id,
        asset_id=sensor.asset_id,
        line_ids=ut_res.affected_lines,
        now_utc=now_utc,
        corr_window_s=corr_s,
        is_synthetic=src_ev.is_synthetic,
        source_domain="utilities",
        zone_id=sensor.zone_id,
    )

    est_margin_loss = (
        round(prod.contribution_margin_at_risk_per_hour * (prod.estimated_downtime_min / 60.0), 2)
        if prod.contribution_margin_at_risk_per_hour is not None else 0.0
    )
    est_energy_cost = float(energy_assess.est_cost) if (energy_assess and energy_assess.supported and energy_assess.est_cost is not None) else 0.0
    total_cost_exposure = est_margin_loss + est_energy_cost
    confidence = 0.94 if ut_res.history_matches else 0.88

    sources = [
        f"Tag {sensor_id} ({ut_res.latest_value:.2f} {ut_res.unit})",
        f"Dependency map ({sensor.asset_id} -> {', '.join(ut_res.affected_lines) or 'none'})",
        f"Production context ({prod.production_state_status}; {len(prod.impacted_orders)} live orders evidenced)",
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
        est_cost_exposure=total_cost_exposure,
        confidence=confidence,
        sources=sources,
    )

    if existing_case:
        case = existing_case
        case.affected_zones = list(dict.fromkeys([*(case.affected_zones or []), sensor.zone_id]))
        case.affected_lines = list(dict.fromkeys([*(case.affected_lines or []), *ut_res.affected_lines]))
        case.affected_assets = list(dict.fromkeys([*(case.affected_assets or []), sensor.asset_id, *ut_res.downstream_assets]))
        case.domains_involved = list(dict.fromkeys([*(case.domains_involved or []), *relevant_agents]))
        if ut_res.is_critical:
            case.severity = "Critical"
            case.is_emergency = True
        if prio_score > case.priority_score:
            case.priority_score = prio_score
            case.priority_rank_label = prio_label
            case.priority_breakdown = prio_breakdown
        _link_case_source_event(case, src_ev)
        alarm.case_id = case.id

        latest_reading = db.scalar(
            select(TelemetryReading)
            .where(TelemetryReading.plant_id == resolved_plant_id, TelemetryReading.sensor_id == sensor_id)
            .order_by(desc(TelemetryReading.ts_utc))
            .limit(1)
        )
        reading_age_seconds = (
            (ensure_utc(now_utc) - ensure_utc(latest_reading.ts_utc)).total_seconds()
            if latest_reading else None
        )
        ev_sensor = create_evidence(
            db,
            case_id=case.id,
            evidence_type="SENSOR",
            source=f"{sensor_id} ({sensor.source_protocol})",
            description=(
                f"{ut_res.threshold_expr}; persisted {ut_res.persistence_samples}/{ut_res.required_samples}s "
                f"(quality={ut_res.quality_flag}; received {ensure_utc(now_utc).isoformat()})"
            ),
            unit=sensor.unit,
            quality_flag=ut_res.quality_flag,
            payload={
                "source_event_id": src_ev.id,
                "alarm_id": alarm.id,
                "sensor_id": sensor_id,
                "asset_id": sensor.asset_id,
                "zone_id": sensor.zone_id,
                "reading_id": latest_reading.id if latest_reading else None,
                "reading_ts_utc": ensure_utc(latest_reading.ts_utc).isoformat() if latest_reading else None,
                "reading_age_seconds": round(reading_age_seconds, 1) if reading_age_seconds is not None else None,
                "reading_source_system": latest_reading.source_system if latest_reading else None,
                "reading_quality": latest_reading.quality_flag if latest_reading else ut_res.quality_flag,
                "value": ut_res.latest_value,
                "unit": ut_res.unit,
                "rule_code": ut_res.rule_code,
                "persistence_samples": ut_res.persistence_samples,
                "required_samples": ut_res.required_samples,
                "history_matches": ut_res.history_matches,
            },
            at_utc=now_utc,
        )
        ev_orders = create_evidence(
            db,
            case_id=case.id,
            evidence_type="ORDER",
            source="Production Order Context",
            description=(
                f"Production state {prod.production_state_status}; stopped lines: {prod.stopped_lines}; "
                f"unverified lines: {prod.unverified_line_ids}; output loss estimate {prod.total_output_loss_uph} u/h"
            ),
            quality_flag="good" if prod.production_state_status in {"not_applicable", "ready"} else "unverified",
            payload={
                "source_event_id": src_ev.id,
                "event_ts_utc": ensure_utc(now_utc).isoformat(),
                "impacted_orders": prod.impacted_orders,
                "production_state_status": prod.production_state_status,
                "unverified_line_ids": prod.unverified_line_ids,
                "output_loss_uph_estimated": prod.total_output_loss_uph,
                "contribution_margin_loss_estimated": est_margin_loss if prod.contribution_margin_at_risk_per_hour is not None else None,
                "currency_code": plant.currency_code,
            },
            at_utc=now_utc,
        )
        evidence_ids = [ev_sensor.evidence_code, ev_orders.evidence_code]
        if energy_assess:
            ev_meter = create_evidence(
                db,
                case_id=case.id,
                evidence_type="METER",
                source="Energy Meter Boundaries",
                description=energy_assess.reason,
                unit="kWh",
                quality_flag="good" if energy_assess.supported else "unsupported_boundary",
                payload={
                    "source_event_id": src_ev.id,
                    "event_ts_utc": ensure_utc(now_utc).isoformat(),
                    "supported": energy_assess.supported,
                    "per_line": energy_assess.per_line,
                    "meter_boundaries": energy_assess.meter_boundaries_used,
                    "tariff_name": energy_assess.tariff_name,
                    "est_kwh": energy_assess.est_kwh if energy_assess.supported else None,
                    "est_cost": energy_assess.est_cost if energy_assess.supported else None,
                    "currency_code": plant.currency_code if energy_assess.supported else None,
                    "value_stage": "estimated" if energy_assess.supported else "unavailable",
                },
                at_utc=now_utc,
            )
            evidence_ids.append(ev_meter.evidence_code)

        eligibility, exclusions = evaluate_workforce_candidates(
            db,
            required_skill=req_skill,
            target_shift=shift_id,
            target_line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
            need_loto=need_loto,
            case_id=case.id,
            request_type="MAINT_CREW_REQUIRED",
            persist=True,
            plant_id=resolved_plant_id,
        )
        chosen_cand = eligibility[0] if eligibility else None
        roster_max_age = (LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS if plant.is_synthetic else
                          get_num_config(tmap, "workforce_roster_max_age_seconds", 0))
        roster_import_at = db.scalar(
            select(AuditEvent.created_at_utc)
            .where(AuditEvent.plant_id == resolved_plant_id, AuditEvent.kind == "workforce_roster_import")
            .order_by(desc(AuditEvent.created_at_utc))
            .limit(1)
        )
        roster_age_seconds = (
            (ensure_utc(utcnow()) - ensure_utc(roster_import_at)).total_seconds()
            if roster_import_at else None
        )
        roster_fresh = plant.is_synthetic or bool(
            roster_age_seconds is not None
            and -30 <= roster_age_seconds <= roster_max_age
        )
        ev_roster = create_evidence(
            db,
            case_id=case.id,
            evidence_type="ROSTER",
            source=f"Workforce Roster ({shift_id})",
            description=(
                f"{len(eligibility)} eligible, {len(exclusions)} excluded for {req_skill}; "
                f"roster {'fresh' if roster_fresh else 'unverified'}"
            ),
            quality_flag="good" if roster_fresh else "unverified",
            payload={
                "source_event_id": src_ev.id,
                "event_ts_utc": ensure_utc(now_utc).isoformat(),
                "roster_import_at_utc": ensure_utc(roster_import_at).isoformat() if roster_import_at else None,
                "roster_age_seconds": round(roster_age_seconds, 1) if roster_age_seconds is not None else None,
                "max_roster_age_seconds": roster_max_age,
                "required_skill": req_skill,
                "shift_id": shift_id,
                "line_id": ut_res.affected_lines[0] if ut_res.affected_lines else None,
                "need_loto": need_loto,
                "roster_fresh": roster_fresh,
                "eligible_count": len(eligibility),
                "excluded_count": len(exclusions),
                "selected_employee_id": chosen_cand.employee_id if chosen_cand and roster_fresh else None,
                "excluded_reasons": [reason for candidate in exclusions for reason in candidate.excluded_reasons],
            },
            at_utc=now_utc,
        )
        evidence_ids.append(ev_roster.evidence_code)
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=case.id,
                domain="utilities",
                finding_type="UTILITY_FAULT_CORRELATED",
                title=f"{sensor.asset_id} {ut_res.rule_name} — correlated signal",
                summary=(
                    f"{ut_res.threshold_expr}; probable cause: {ut_res.probable_cause}; "
                    f"affected lines: {', '.join(ut_res.affected_lines) or 'none'}."
                ),
                severity=alarm.severity,
                confidence=confidence,
                evidence_ids=[ev_sensor.evidence_code, ev_orders.evidence_code],
                metrics={
                    "source_event_id": src_ev.id,
                    "alarm_id": alarm.id,
                    "sensor_id": sensor_id,
                    "asset_id": sensor.asset_id,
                    "zone_id": sensor.zone_id,
                    "event_ts_utc": ensure_utc(now_utc).isoformat(),
                    "reading_ts_utc": ensure_utc(latest_reading.ts_utc).isoformat() if latest_reading else None,
                    "quality_flag": ut_res.quality_flag,
                    "value": ut_res.latest_value,
                    "unit": ut_res.unit,
                    "affected_lines": ut_res.affected_lines,
                    "downstream_assets": ut_res.downstream_assets,
                    "production_state_status": prod.production_state_status,
                    "production_state_unverified_lines": prod.unverified_line_ids,
                    "energy_assessment_evidence_id": ev_meter.evidence_code if energy_assess else None,
                    "workforce_evidence_id": ev_roster.evidence_code,
                },
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )
        if energy_assess:
            db.add(
                AgentFinding(
                    id=str(uuid.uuid4()),
                    case_id=case.id,
                    domain="energy",
                    finding_type="IDLE_LOAD_ASSESSMENT_CORRELATED",
                    title=f"Idle-load assessment for correlated utility fault ({sensor.asset_id})",
                    summary=(
                        f"Estimated {energy_assess.est_kwh} kWh / {sym}{energy_assess.est_cost:,.0f}; pending M&V. {energy_assess.reason}"
                        if energy_assess.supported else f"Calculation unavailable: {energy_assess.reason}"
                    ),
                    severity="Medium" if energy_assess.supported else "Low",
                    confidence=derive_confidence(
                        [{"measured": energy_assess.supported, "quality": "good" if energy_assess.supported else "unknown"}],
                        is_synthetic=plant.is_synthetic,
                    )[0] or 0.0,
                    evidence_ids=[ev_meter.evidence_code],
                    metrics={
                        "source_event_id": src_ev.id,
                        "supported": energy_assess.supported,
                        "est_kwh": energy_assess.est_kwh if energy_assess.supported else None,
                        "est_cost": energy_assess.est_cost if energy_assess.supported else None,
                        "currency_code": plant.currency_code if energy_assess.supported else None,
                        "value_stage": "estimated" if energy_assess.supported else "unavailable",
                        "confidence_basis": derive_confidence(
                            [{"measured": energy_assess.supported, "quality": "good" if energy_assess.supported else "unknown"}],
                            is_synthetic=plant.is_synthetic,
                        )[1],
                    },
                    is_deterministic=True,
                    created_at_utc=ensure_utc(now_utc),
                )
            )
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=case.id,
                domain="workforce",
                finding_type="TECHNICIAN_ELIGIBILITY_CORRELATED",
                title=f"Current maintenance crew eligibility for {sensor.asset_id}",
                summary=(
                    f"Selected {chosen_cand.name} ({chosen_cand.employee_id}) for {req_skill}."
                    if chosen_cand and roster_fresh
                    else f"No currently verified {req_skill} candidate; {len(exclusions)} excluded, roster {'fresh' if roster_fresh else 'stale or unavailable'}."
                ),
                severity="Medium",
                confidence=derive_confidence(
                    [{"measured": bool(chosen_cand and roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                    is_synthetic=plant.is_synthetic,
                )[0] or 0.0,
                evidence_ids=[ev_roster.evidence_code],
                metrics={
                    "source_event_id": src_ev.id,
                    "required_skill": req_skill,
                    "eligible_count": len(eligibility),
                    "excluded_count": len(exclusions),
                    "selected_employee_id": chosen_cand.employee_id if chosen_cand else None,
                    "roster_fresh": roster_fresh,
                    "roster_age_seconds": roster_age_seconds,
                    "confidence_basis": derive_confidence(
                        [{"measured": bool(chosen_cand and roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                        is_synthetic=plant.is_synthetic,
                    )[1],
                },
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )

        _acquire_xact_lock(db, "utility_restore_case_asset", f"{case.id}:{sensor.asset_id}")
        work_req = db.scalar(
            select(WorkAction)
            .where(
                WorkAction.case_id == case.id,
                WorkAction.domain == "utilities",
                WorkAction.action_kind == "ut_restore",
                WorkAction.asset_id == sensor.asset_id,
                WorkAction.status.in_(["Pending Approval", "Assigned", "In Progress"]),
            )
            .order_by(desc(WorkAction.created_at_utc))
        )
        action_deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)
        target_digest = hashlib.sha256(f"{sensor.asset_id}|{src_ev.id}".encode("utf-8")).hexdigest()[:8]
        # Each source event gets its own traceable recommendation even when its action is reused.
        rec_id = f"REC-{case.case_code}-U-{target_digest}"
        expected_benefit = (
            f"Restore estimated {prod.total_output_loss_uph:.0f} units/h across {', '.join(ut_res.affected_lines) or sensor.asset_id}; "
            f"estimated exposure {sym}{total_cost_exposure:,.0f} (not verified)."
        )
        risk_constraints = "Restricted LOTO isolation and repair require current human approval and permit-to-work; no equipment control is performed by SmartPlant."
        recommendation = {
            "id": rec_id,
            "domain": "utilities",
            "title": f"Isolate (LOTO), inspect, and restore {sensor.asset_id} ({ut_res.rule_name})",
            "reason": f"{ut_res.threshold_expr}; probable cause: {ut_res.probable_cause}; correlation: {corr_reason}.",
            "evidence_ids": evidence_ids,
            "confidence": confidence,
            "expected_benefit": expected_benefit,
            "risks_constraints": risk_constraints,
            "owner_role": ut_res.owner_role,
            "owner_name": chosen_cand.name if chosen_cand and roster_fresh else _owner_name_for_role(db, ut_res.owner_role, resolved_plant_id),
            "deadline_utc": action_deadline.isoformat(),
            "approval_required": True,
            "restricted_action_type": "equipment_isolation",
            "allowed_auto_action": False,
        }
        current_recs = list(case.recommendations or [])
        existing_rec = next((row for row in current_recs if row.get("id") == rec_id), None)
        if existing_rec:
            refreshed = dict(existing_rec)
            refreshed["evidence_ids"] = list(dict.fromkeys([*(refreshed.get("evidence_ids") or []), *evidence_ids]))
            refreshed["reason"] = recommendation["reason"]
            current_recs = [refreshed if row.get("id") == rec_id else row for row in current_recs]
        else:
            current_recs.append(recommendation)

        work_action_created = work_req is None
        if work_req is None:
            work_req = _create_work_action_once(
                db,
                case_id=case.id,
                domain="utilities",
                action_kind="ut_restore",
                title=str(recommendation["title"]),
                description=(f"Execute under LOTO and permit-to-work. {ut_res.probable_cause}. "
                             "Advisory workflow only; no PLC/SCADA or equipment writes."),
                asset_id=sensor.asset_id,
                line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
                employee_id=chosen_cand.employee_id if chosen_cand and roster_fresh else None,
                owner_role=ut_res.owner_role,
                owner_name=chosen_cand.name if chosen_cand else _owner_name_for_role(db, ut_res.owner_role, resolved_plant_id),
                requires_approval=True,
                restricted_action_type="equipment_isolation",
                recommendation_id=rec_id,
                expected_benefit=expected_benefit,
                risks_constraints=risk_constraints,
                confidence=confidence,
                status="Pending Approval",
                due_utc=action_deadline,
                requester_issuer=actor.issuer,
                requester_subject=actor.subject,
                now_utc=now_utc,
            )
            if chosen_cand and chosen_cand.requires_approval and chosen_cand.restricted_action_type:
                wf_rec_id = f"{rec_id[:42]}-W"
                wf_rec_title = f"Approve {chosen_cand.restricted_action_type} for {chosen_cand.name} ({chosen_cand.employee_id})"
                current_recs.append({
                    "id": wf_rec_id,
                    "domain": "workforce",
                    "title": wf_rec_title,
                    "reason": "; ".join(chosen_cand.reasons),
                    "evidence_ids": [ev_roster.evidence_code],
                    "confidence": derive_confidence(
                        [{"measured": bool(roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                        is_synthetic=plant.is_synthetic,
                    )[0],
                    "expected_benefit": f"Provides eligible {req_skill} maintenance coverage (OT estimate {sym}{chosen_cand.est_ot_cost:,.0f}).",
                    "risks_constraints": "Current overtime/reassignment policy and rest/certification checks apply; no HRMS write is performed.",
                    "owner_role": "Workforce Coordinator",
                    "owner_name": _owner_name_for_role(db, "Workforce Coordinator", resolved_plant_id),
                    "deadline_utc": action_deadline.isoformat(),
                    "approval_required": True,
                    "restricted_action_type": chosen_cand.restricted_action_type,
                    "allowed_auto_action": False,
                })
                wf_action = _create_work_action_once(
                    db,
                    case_id=case.id,
                    domain="workforce",
                    action_kind="wf_assign",
                    title=wf_rec_title,
                    description=f"Reasons: {'; '.join(chosen_cand.reasons)}. Approval required before assignment.",
                    asset_id=sensor.asset_id,
                    line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
                    employee_id=chosen_cand.employee_id,
                    required_skill_code=req_skill if not plant.is_synthetic else None,
                    requires_loto=need_loto if not plant.is_synthetic else None,
                    owner_role="Workforce Coordinator",
                    owner_name=_owner_name_for_role(db, "Workforce Coordinator", resolved_plant_id),
                    requires_approval=True,
                    restricted_action_type=chosen_cand.restricted_action_type,
                    recommendation_id=wf_rec_id,
                    expected_benefit=f"Provides eligible {req_skill} maintenance coverage",
                    risks_constraints="Requires human approval for overtime/reassignment.",
                    confidence=derive_confidence(
                        [{"measured": bool(chosen_cand and roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                        is_synthetic=plant.is_synthetic,
                    )[0],
                    status="Pending Approval",
                    due_utc=action_deadline,
                    requester_issuer=actor.issuer,
                    requester_subject=actor.subject,
                    now_utc=now_utc,
                )
                work_req.depends_on_action_ids = [wf_action.id]
                plan_version = int(db.scalar(select(func.max(ApprovalRecord.plan_version)).where(ApprovalRecord.case_id == case.id)) or 0) + 1
                _create_approval_once(
                    db, case_id=case.id, plan_version=plan_version, level=case.approval_level,
                    action_scope=f"{chosen_cand.restricted_action_type} ({chosen_cand.employee_id}) for {src_ev.id[:8]}",
                    restricted_action_type=chosen_cand.restricted_action_type,
                    required_roles=["Workforce Coordinator", "Production Line Supervisor"],
                    due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s), now_utc=now_utc, action_id=wf_action.id,
                )
            else:
                plan_version = int(db.scalar(select(func.max(ApprovalRecord.plan_version)).where(ApprovalRecord.case_id == case.id)) or 0) + 1
            _create_approval_once(
                db,
                case_id=case.id,
                plan_version=plan_version,
                level=case.approval_level,
                action_scope=f"Equipment isolation ({sensor.asset_id}) for {src_ev.id[:8]}",
                restricted_action_type="equipment_isolation",
                required_roles=["Production Line Supervisor", ut_res.owner_role],
                due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
                now_utc=now_utc,
                action_id=work_req.id,
            )
        approval = None
        if work_req.status == "Pending Approval":
            approval = db.scalar(
                select(ApprovalRecord)
                .where(
                    ApprovalRecord.action_id == work_req.id,
                    ApprovalRecord.status.in_(["Pending", "Approved"]),
                )
                .order_by(desc(ApprovalRecord.created_at_utc))
            )
            if approval is None:
                _assert_live_action_assignee_eligible(db, action=work_req, case=case, now_utc=now_utc)
                plan_version = int(db.scalar(
                    select(func.max(ApprovalRecord.plan_version)).where(ApprovalRecord.case_id == case.id)
                ) or 0) + 1
                approval = _create_approval_once(
                    db,
                    case_id=case.id,
                    plan_version=plan_version,
                    level=case.approval_level,
                    action_scope=f"Equipment isolation ({sensor.asset_id})",
                    restricted_action_type=work_req.restricted_action_type or "equipment_isolation",
                    required_roles=["Production Line Supervisor", ut_res.owner_role],
                    due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
                    now_utc=now_utc,
                    action_id=work_req.id,
                )
        case.recommendations = _validate_recommendations(current_recs)
        case.options_compared = [
            *(case.options_compared or []),
            {
                "option": f"Controlled LOTO inspection and repair for {sensor.asset_id}",
                "est_downtime_min": prod.estimated_downtime_min,
                "est_cost_exposure": total_cost_exposure,
                "value_stage": "estimated",
                "source_event_id": src_ev.id,
                "risk": risk_constraints,
                "verdict": "Approval required" if work_req.status == "Pending Approval" else "Existing action retained",
            },
        ]
        bi = dict(case.business_impact or {})
        bi["utilities_latest_assessment"] = {
            "source_event_id": src_ev.id,
            "alarm_id": alarm.id,
            "event_ts_utc": ensure_utc(now_utc).isoformat(),
            "reading_ts_utc": ensure_utc(latest_reading.ts_utc).isoformat() if latest_reading else None,
            "reading_age_seconds": round(reading_age_seconds, 1) if reading_age_seconds is not None else None,
            "quality_flag": ut_res.quality_flag,
            "production_state_status": prod.production_state_status,
            "estimated_downtime_min": prod.estimated_downtime_min,
            "estimated_contribution_margin_loss": est_margin_loss if prod.contribution_margin_at_risk_per_hour is not None else None,
            "estimated_energy_cost": est_energy_cost if energy_assess and energy_assess.supported else None,
            "currency_code": plant.currency_code,
            "roster_fresh": roster_fresh,
        }
        case.business_impact = bi
        case_event = append_case_event(
            db,
            case,
            event_kind="correlated",
            to_status=None,
            actor_role="Utilities Agent",
            actor_name="Recovery Coordinator",
            summary=f"Correlated {sensor.asset_id} ({sensor_id}) into {case.case_code}: {corr_reason}. Action {work_req.action_code} retained/created.",
            details={
                "source_event_id": src_ev.id,
                "alarm_id": alarm.id,
                "evidence_ids": evidence_ids,
                "recommendation_id": rec_id,
                "work_action_id": work_req.id,
                "approval_id": approval.id if approval else None,
                "work_action_created": work_action_created,
                "quality_flag": ut_res.quality_flag,
                "reading_ts_utc": ensure_utc(latest_reading.ts_utc).isoformat() if latest_reading else None,
                "correlation_reason": corr_reason,
            },
            at_utc=now_utc,
        )
        log_audit(
            db,
            plant_id=resolved_plant_id,
            case_id=case.id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            actor_issuer=actor.issuer,
            actor_subject=actor.subject,
            kind="utility_case_correlated",
            message=f"Utility event {src_ev.id} and alarm {alarm.id} correlated to {case.case_code}.",
            details={"case_event_id": case_event.id, "action_id": work_req.id, "recommendation_id": rec_id},
            at_utc=now_utc,
        )
        execute_allowed_digital_tool(
            db,
            tool_name="notify_owner",
            plant_id=resolved_plant_id,
            case=case,
            actor=actor,
            now_utc=now_utc,
            recommendation_id=rec_id,
            params={
                "target_roles": [ut_res.owner_role, "Production Line Supervisor"],
                "severity": "critical" if ut_res.is_critical else "warn",
                "subject": f"[{prio_label}] {case.case_code}: Utility fault {sensor.asset_id} {src_ev.id[:8]}",
                "body": f"{ut_res.threshold_expr}; evidence {ev_sensor.evidence_code}; action {work_req.action_code} is {work_req.status}.",
            },
        )
        recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
        _rank_and_persist_case_recovery_plan(db, case=case, now_utc=now_utc, source_event_id=src_ev.id)
        record_agent_run(
            db,
            plant_id=resolved_plant_id,
            agent_name="RecoveryCoordinator",
            trigger_kind="utility_sensor_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=parent_run_id,
            source_event_id=src_ev.id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=evidence_ids,
            recommendation_ids=[rec_id],
            permitted_tools_used=["open_or_correlate_case", "record_evidence", "notify_owner"],
            summary=f"Reassessed correlated utility evidence on {case.case_code}; approval-gated action {work_req.action_code} tracked.",
        )
        live_bus.emit_durable(
            db,
            event_type="case_updated",
            data={"plant_id": resolved_plant_id, "case_id": case.id, "case_code": case.case_code},
            plant_id=resolved_plant_id,
            case_id=case.id,
            source_event_id=src_ev.id,
        )
        result = {"status": "correlated", "case_id": case.id, "case_code": case.case_code}
        src_ev.result_payload = result
        db.commit()
        return result

    case_id = str(uuid.uuid4())
    case_code = _next_case_code(db)
    owner_role = ut_res.owner_role
    owner_name = _owner_name_for_role(db, owner_role, resolved_plant_id)
    chosen_cand = eligible_cands[0] if eligible_cands else None
    action_deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)

    business_impact = {
        "currency_code": plant.currency_code,
        "currency_symbol": sym,
        "stopped_lines": prod.stopped_lines,
        "exposed_lines": prod.exposed_lines,
        "output_loss_uph": prod.total_output_loss_uph,
        "revenue_at_risk_per_hour": prod.revenue_at_risk_per_hour,
        "revenue_at_risk_hr": prod.revenue_at_risk_per_hour,
        "contribution_margin_at_risk_per_hour": prod.contribution_margin_at_risk_per_hour,
        "estimated_contribution_margin_loss": est_margin_loss if prod.contribution_margin_at_risk_per_hour is not None else None,
        "contribution_margin_basis_available": prod.contribution_margin_at_risk_per_hour is not None,
        "estimated_downtime_min": prod.estimated_downtime_min,
        "production_state_status": prod.production_state_status,
        "production_state_unverified_lines": prod.unverified_line_ids,
        "estimated_total_exposure": total_cost_exposure,
        "highest_order_urgency": prod.highest_order_urgency,
        "impacted_orders": prod.impacted_orders,
        "energy_idle_supported": energy_assess.supported if energy_assess else False,
        "energy_idle_note": energy_assess.reason if energy_assess else "Not evaluated",
        "estimated_avoidable_kwh": energy_assess.est_kwh if (energy_assess and energy_assess.supported) else None,
        "estimated_avoidable": energy_assess.est_cost if (energy_assess and energy_assess.supported) else None,
        "estimated_avoidable_cost": energy_assess.est_cost if (energy_assess and energy_assess.supported) else None,
        "staffing_implication": (
            f"1x {req_skill} technician matched: {chosen_cand.name} ({chosen_cand.kind})"
            if chosen_cand
            else f"No eligible {req_skill} technician on {shift_id}; escalation needed"
        ),
        "is_synthetic": src_ev.is_synthetic,
    }

    case = IncidentCase(
        repeat_of_case_id=_find_recent_closed_case_for_asset(db, event=src_ev, tmap=tmap),
        id=case_id,
        case_code=case_code,
        plant_id=resolved_plant_id,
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
        is_synthetic=src_ev.is_synthetic,
    )
    db.add(case)
    db.flush()

    _link_case_source_event(case, src_ev)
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
        description=(
            f"Production state {prod.production_state_status}; stopped lines: {prod.stopped_lines}; "
            f"unverified lines: {prod.unverified_line_ids}; output loss {prod.total_output_loss_uph} u/h"
        ),
        quality_flag="good" if prod.production_state_status in {"not_applicable", "ready"} else "unverified",
        payload={"orders": prod.impacted_orders, "production_state_status": prod.production_state_status, "unverified_line_ids": prod.unverified_line_ids},
        at_utc=now_utc,
    )
    ev_codes = [ev_sensor.evidence_code, ev_orders.evidence_code]

    append_case_event(
        db,
        case,
        event_kind="detected",
        to_status="Detected",
        actor_role="Utilities Agent",
        actor_name="Deterministic Rule Engine",
        summary=f"Rule {ut_res.rule_code} confirmed on {sensor_id}: {ut_res.threshold_expr}. Auto-executed digital triage: open_or_correlate_case, record_evidence.",
        details={"evidence_used": [ev_sensor.evidence_code], "auto_tools": ["open_or_correlate_case", "record_evidence"]},
        at_utc=now_utc,
    )
    append_case_event(
        db,
        case,
        event_kind="correlated",
        to_status="Case Opened",
        actor_role="Recovery Coordinator",
        actor_name="Correlation Bus",
        summary=f"Opened unified case {case_code} ({prio_label}, score {prio_score}). Selective agents invoked: {', '.join(relevant_agents)}.",
        details={"agents_invoked": relevant_agents, "evidence_used": ev_codes},
        at_utc=now_utc,
    )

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
            metrics={"value": ut_res.latest_value, "unit": sensor.unit, "affected_lines": ut_res.affected_lines, "history": ut_res.history_matches, "production_state_status": prod.production_state_status, "production_state_unverified_lines": prod.unverified_line_ids},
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
        ev_codes.append(ev_meter.evidence_code)
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=case.id,
                domain="energy",
                finding_type="IDLE_LOAD_ASSESSMENT",
                title="Boundary-checked standby / idle load assessment",
                summary=(
                    f"Idle load {energy_assess.total_idle_kw:.1f} kW (avoidable {energy_assess.avoidable_kw:.1f} kW) -> "
                    f"est. {energy_assess.est_kwh} kWh / {sym}{energy_assess.est_cost:,.0f} (ESTIMATE — pending M&V). {energy_assess.reason}"
                    if energy_assess.supported
                    else f"Idle load calculation withheld: {energy_assess.reason}"
                ),
                severity="Medium" if energy_assess.supported else "Low",
                confidence=derive_confidence(
                    [{"measured": energy_assess.supported, "quality": "good" if energy_assess.supported else "unknown"}],
                    is_synthetic=plant.is_synthetic,
                )[0] or 0.0,
                evidence_ids=[ev_meter.evidence_code],
                metrics={"supported": energy_assess.supported, "est_kwh": energy_assess.est_kwh, "est_cost": energy_assess.est_cost, "confidence_basis": derive_confidence([{ "measured": energy_assess.supported, "quality": "good" if energy_assess.supported else "unknown" }], is_synthetic=plant.is_synthetic)[1]},
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )
        if energy_assess.supported and ut_res.affected_lines:
            execute_allowed_digital_tool(
                db,
                tool_name="create_pending_mv_record",
                plant_id=resolved_plant_id,
                case=case,
                actor=ActorContext("Recovery Coordinator", "Digital Policy Router", resolved_plant_id),
                now_utc=now_utc,
                recommendation_id=f"REC-{case.case_code}-1",
                params={
                    "line_id": ut_res.affected_lines[0],
                    "asset_id": sensor.asset_id,
                    "measure_type": "standby_cut",
                    "est_kwh": energy_assess.est_kwh,
                    "est_cost": energy_assess.est_cost,
                },
            )

    if "workforce" in relevant_agents:
        evaluate_workforce_candidates(
            db,
            required_skill=req_skill,
            target_shift=shift_id,
            target_line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
            need_loto=need_loto,
            case_id=case.id,
            request_type="MAINT_CREW_REQUIRED",
            persist=True,
            plant_id=resolved_plant_id,
        )
        ev_wf = create_evidence(
            db,
            case_id=case.id,
            evidence_type="ROSTER",
            source=f"Workforce Roster ({shift_id})",
            description=f"{len(eligible_cands)} eligible, {len(excluded_cands)} excluded for {req_skill}",
            payload={"top_candidate": chosen_cand.employee_id if chosen_cand else None},
            at_utc=now_utc,
        )
        ev_codes.append(ev_wf.evidence_code)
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
                confidence=derive_confidence(
                    [{"measured": bool(chosen_cand), "quality": "good" if chosen_cand else "unknown"}],
                    is_synthetic=plant.is_synthetic,
                )[0] or 0.0,
                evidence_ids=[ev_wf.evidence_code],
                metrics={"eligible_count": len(eligible_cands), "excluded_count": len(excluded_cands), "chosen": chosen_cand.employee_id if chosen_cand else None, "confidence_basis": derive_confidence([{ "measured": bool(chosen_cand), "quality": "good" if chosen_cand else "unknown" }], is_synthetic=plant.is_synthetic)[1]},
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )

    # Structured Recommendations & Options Compared
    rec_id = f"REC-{case_code}-1"
    expected_benefit_txt = (
        f"Restore {prod.total_output_loss_uph:.0f} units/h across {', '.join(ut_res.affected_lines) or sensor.asset_id}; "
        f"mitigate {sym}{total_cost_exposure:,.0f} exposure"
    )
    risks_txt = (
        "Requires LOTO equipment isolation & permit-to-work; line output remains halted during repair."
    )
    recs = [
        {
            "id": rec_id,
            "domain": "utilities",
            "title": f"Isolate (LOTO), inspect, and restore {sensor.asset_id} ({ut_res.rule_name})",
            "reason": f"{ut_res.threshold_expr}; probable cause: {ut_res.probable_cause}",
            "evidence_ids": ev_codes,
            "confidence": confidence,
            "expected_benefit": expected_benefit_txt,
            "risks_constraints": risks_txt,
            "owner_role": owner_role,
            "owner_name": chosen_cand.name if chosen_cand else owner_name,
            "deadline_utc": action_deadline.isoformat(),
            "approval_required": True,
            "restricted_action_type": "equipment_isolation",
            "allowed_auto_action": False,
        }
    ]
    roster_fresh = _roster_import_is_current(db, plant, get_num_config(tmap, "workforce_roster_max_age_seconds", 0))
    if chosen_cand and chosen_cand.requires_approval:
        recs.append(
            {
                "id": f"REC-{case_code}-2",
                "domain": "workforce",
                "title": f"Approve {chosen_cand.restricted_action_type} for {chosen_cand.name} ({chosen_cand.employee_id})",
                "reason": "; ".join(chosen_cand.reasons),
                "evidence_ids": [ev_codes[-1]],
                "confidence": derive_confidence(
                    [{"measured": bool(chosen_cand and roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                    is_synthetic=plant.is_synthetic,
                )[0],
                "expected_benefit": f"Covers {req_skill} repair immediately (OT est. {sym}{chosen_cand.est_ot_cost:,.0f})",
                "risks_constraints": "Subject to weekly OT cap and shift rest-hour policy; requires manager authorization.",
                "owner_role": "Workforce Coordinator",
                "owner_name": _owner_name_for_role(db, "Workforce Coordinator", resolved_plant_id),
                "deadline_utc": action_deadline.isoformat(),
                "approval_required": True,
                "restricted_action_type": chosen_cand.restricted_action_type,
                "allowed_auto_action": False,
            }
        )

    options_compared: list[dict[str, Any]] = [
        {
            "option": "Option A (Recommended): Controlled LOTO Isolation & Targeted Repair",
            "est_downtime_min": prod.estimated_downtime_min,
            "est_cost_exposure": total_cost_exposure,
            "risk": "Low — verified LOTO isolation + 20s recovery stability check",
            "verdict": "Recommended",
        },
        {
            "option": "Option B: Redundant Standby / Reduced-Load Operation During Inspection",
            "est_downtime_min": None,
            "est_cost_exposure": None,
            "risk": "Medium/High — pressure instability may trigger repeat line trip or scrap",
            "verdict": "Fallback only if standby capacity verified",
        },
    ]
    case.recommendations = _validate_recommendations(recs)
    options_compared_new: list[dict[str, Any]] = list(options_compared)
    case.options_compared = options_compared_new

    work_req = _create_work_action_once(
        db,
        case_id=case.id,
        domain="utilities",
        action_kind="ut_restore",
        title=case.recommendations[0]["title"],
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
        recommendation_id=rec_id,
        expected_benefit=expected_benefit_txt,
        risks_constraints=risks_txt,
        confidence=confidence,
        status="Pending Approval",
        due_utc=action_deadline,
        requester_issuer=actor.issuer,
        requester_subject=actor.subject,
        now_utc=now_utc,
    )

    opened_wf_action: WorkAction | None = None
    if chosen_cand and chosen_cand.requires_approval and chosen_cand.restricted_action_type:
        opened_wf_action = _create_work_action_once(
            db,
            case_id=case.id,
            domain="workforce",
            action_kind="wf_assign",
            title=f"Approve {chosen_cand.restricted_action_type}: deploy {chosen_cand.name} ({chosen_cand.employee_id})",
            description=f"Reasons: {'; '.join(chosen_cand.reasons)}. Est. OT cost {sym}{chosen_cand.est_ot_cost:,.0f}.",
            asset_id=sensor.asset_id,
            line_id=ut_res.affected_lines[0] if ut_res.affected_lines else None,
            employee_id=chosen_cand.employee_id,
            required_skill_code=req_skill if not plant.is_synthetic else None,
            requires_loto=need_loto if not plant.is_synthetic else None,
            owner_role="Workforce Coordinator",
            owner_name=_owner_name_for_role(db, "Workforce Coordinator", resolved_plant_id),
            requires_approval=True,
            restricted_action_type=chosen_cand.restricted_action_type,
            recommendation_id=f"REC-{case_code}-2",
            expected_benefit=f"Provides eligible {req_skill} coverage",
            risks_constraints="Requires human approval for overtime/reassignment",
            confidence=derive_confidence(
                [{"measured": roster_fresh, "quality": "good" if roster_fresh else "stale"}],
                is_synthetic=src_ev.is_synthetic,
            )[0],
            status="Pending Approval",
            due_utc=action_deadline,
            requester_issuer=actor.issuer,
            requester_subject=actor.subject,
            now_utc=now_utc,
        )

    if opened_wf_action:
        work_req.depends_on_action_ids = [opened_wf_action.id]

    req_roles = ["Production Line Supervisor", owner_role]
    appr = _create_approval_once(
        db,
        case_id=case.id,
        plan_version=1,
        level=0,
        action_scope=f"Equipment isolation ({sensor.asset_id})",
        restricted_action_type="equipment_isolation",
        required_roles=req_roles,
        due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
        now_utc=now_utc,
        action_id=work_req.id,
    )
    if opened_wf_action and chosen_cand and chosen_cand.restricted_action_type:
        _create_approval_once(
            db,
            case_id=case.id,
            plan_version=1,
            level=0,
            action_scope=f"{chosen_cand.restricted_action_type} ({chosen_cand.employee_id})",
            restricted_action_type=chosen_cand.restricted_action_type,
            required_roles=["Workforce Coordinator", "Production Line Supervisor"],
            due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
            now_utc=now_utc,
            action_id=opened_wf_action.id,
        )
    append_case_event(
        db,
        case,
        event_kind="approval_requested",
        to_status="Pending Approval",
        actor_role="Recovery Coordinator",
        actor_name="Approval Gate",
        summary=f"Recommended {work_req.action_code} ({expected_benefit_txt}); human approval required for restricted action ({appr.restricted_action_type}).",
        details={"recommendation_id": rec_id, "evidence_used": ev_codes, "options_compared": len(options_compared)},
        at_utc=now_utc,
    )

    fallback_narrative = (
        f"[Advisory Summary — Deterministic] {case.title}. Priority {prio_label} ({prio_score}/100). "
        f"Affected lines: {', '.join(ut_res.affected_lines) or 'none'} ({prod.total_output_loss_uph} u/h at risk). "
        f"Recommended technician: {chosen_cand.name if chosen_cand else 'Pending assignment'}. "
        "All actions require human approval and LOTO compliance."
    )
    domo_configured = get_settings().domo_configured
    narrative_ctx = {
        "case_code": case.case_code,
        "title": case.title,
        "priority": prio_label,
        "stopped_lines": prod.stopped_lines,
        "output_loss_uph": prod.total_output_loss_uph,
        "probable_cause": ut_res.probable_cause,
        "technician_id": chosen_cand.employee_id if chosen_cand else None,
    }
    case.llm_narrative = {
        "plan_wording": fallback_narrative,
        "source": "deterministic_fallback",
        "model_id": None,
        "enrichment_status": "deferred" if domo_configured else "deterministic_only",
    }

    execute_allowed_digital_tool(
        db,
        tool_name="notify_owner",
        plant_id=resolved_plant_id,
        case=case,
        actor=ActorContext("Recovery Coordinator", "Digital Policy Router", resolved_plant_id),
        now_utc=now_utc,
        recommendation_id=rec_id,
        params={
            "target_roles": [owner_role, "Production Line Supervisor"],
            "severity": "critical" if ut_res.is_critical else "warn",
            "subject": f"[{prio_label}] {case.case_code}: {case.title}",
            "body": f"Owner {owner_name} ({owner_role}) notified. Ack SLA due in {ack_sla_s // 60}m. Affected lines: {', '.join(ut_res.affected_lines)}.",
        },
    )
    log_audit(
        db,
        plant_id=resolved_plant_id,
        actor_role="Recovery Coordinator",
        actor_name="Case Engine",
        kind="case_opened",
        case_id=case.id,
        message=f"Opened {case.case_code} ({prio_label}, score {prio_score}); notified {owner_role}; ack timer started.",
        at_utc=now_utc,
    )
    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    tools_used = ["open_or_correlate_case", "record_evidence", "notify_owner"]
    if energy_assess and energy_assess.supported and ut_res.affected_lines:
        tools_used.insert(2, "create_pending_mv_record")
    coord_run = record_agent_run(
        db,
        plant_id=resolved_plant_id,
        agent_name="RecoveryCoordinator",
        trigger_kind="utility_sensor_event",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=parent_run_id,
        source_event_id=src_ev.id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=ev_codes,
        recommendation_ids=[r["id"] for r in (case.recommendations or []) if r.get("id")],
        permitted_tools_used=tools_used,
        retry_or_fallback_outcome="deterministic_committed_narration_deferred" if domo_configured else "deterministic_fallback_used",
        summary=f"Opened {case.case_code} across {', '.join(relevant_agents)} with deterministic ranking and gated approval.",
    )
    for dom_ag in relevant_agents:
        record_agent_run(
            db,
            plant_id=resolved_plant_id,
            agent_name=f"{dom_ag.capitalize()}Agent",
            trigger_kind="utility_sensor_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=coord_run.id,
            source_event_id=src_ev.id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=ev_codes,
            recommendation_ids=[r["id"] for r in (case.recommendations or []) if r.get("domain") == dom_ag and r.get("id")],
            permitted_tools_used=["create_pending_mv_record"] if (dom_ag == "energy" and "create_pending_mv_record" in tools_used) else ["record_evidence"],
            summary=f"Deterministic {dom_ag} assessment attached to {case.case_code}.",
        )
    live_bus.emit_durable(
        db,
        event_type="case_opened",
        data={"plant_id": resolved_plant_id, "case_id": case.id, "case_code": case.case_code, "priority": prio_label},
        plant_id=resolved_plant_id,
        case_id=case.id,
        source_event_id=src_ev.id,
    )
    opened_result: dict[str, Any] = {
        "status": "case_opened",
        "case_id": case.id,
        "case_code": case.case_code,
        "alarm_id": alarm.id,
        "priority_score": prio_score,
        "priority_rank_label": prio_label,
    }
    src_ev.result_payload = opened_result
    db.commit()
    _schedule_case_narrative_enrichment(
        case_id=case.id,
        plant_id=resolved_plant_id,
        is_synthetic=case.is_synthetic,
        parent_run_id=coord_run.id,
        source_event_id=src_ev.id,
        evidence_context=narrative_ctx,
        fallback_narrative=fallback_narrative,
    )
    return opened_result


def process_energy_event(
    db: Session,
    *,
    measure_type: str,
    line_id: str | None,
    asset_id: str | None,
    idempotency_key: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    source_metadata: dict[str, Any] | None = None,
    parent_run_id: str | None = None,
) -> dict[str, Any]:
    """Unified idempotent workflow for Energy opportunities (ToU shift, air leak, PF, standby)."""
    run_started_utc = utcnow()
    try:
        return _process_energy_event_core(
            db,
            measure_type=measure_type,
            line_id=line_id,
            asset_id=asset_id,
            idempotency_key=idempotency_key,
            actor=actor,
            now_utc=now_utc,
            plant_id=plant_id,
            source_metadata=source_metadata,
            parent_run_id=parent_run_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="EnergyAgent",
            trigger_kind="energy_event",
            started_at_utc=run_started_utc,
            parent_run_id=parent_run_id,
            exc=exc,
            summary=f"Energy event '{measure_type}' failed before completion ({type(exc).__name__}).",
        )
        raise


def _process_energy_event_core(
    db: Session,
    *,
    measure_type: str,
    line_id: str | None,
    asset_id: str | None,
    idempotency_key: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    source_metadata: dict[str, Any] | None = None,
    parent_run_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> dict[str, Any]:
    run_started_utc = run_started_utc or utcnow()
    plant = get_plant(db, plant_id)
    sym = plant.currency_symbol or "₹"
    tmap = get_threshold_map(db, plant_id)
    corr_s = int(get_num_config(tmap, "correlation_window", 1800.0))
    ack_sla_s = int(get_num_config(tmap, "sla_ownership_ack", 300.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    exec_sla_s = int(get_num_config(tmap, "sla_execution", 3600.0))

    src_ev, dup_resp = _check_idempotency_and_record_source(
        db,
        plant_id=plant_id,
        idempotency_key=idempotency_key,
        source_domain="energy",
        event_type=f"ENERGY_{measure_type.upper()}",
        asset_id=asset_id,
        line_id=line_id,
        zone_id=None,
        employee_id=None,
        now_utc=now_utc,
        config_version=plant.config_version,
        payload={"measure_type": measure_type, "line_id": line_id, "asset_id": asset_id, **(source_metadata or {})},
    )
    if dup_resp is not None or src_ev is None:
        return dup_resp or {"status": "suppressed_duplicate"}

    line = db.get(ProductionLine, line_id) if line_id else None
    if line_id and (not line or line.plant_id != plant_id):
        raise ValueError(f"Line '{line_id}' does not belong to plant '{plant_id}'")
    asset = db.get(UtilityAsset, asset_id) if asset_id else None
    if asset_id and (not asset or asset.plant_id != plant_id):
        raise ValueError(f"Asset '{asset_id}' does not belong to plant '{plant_id}'")
    src_ev.zone_id = line.zone_id if line else (asset.zone_id if asset else None)

    evaluation_time = now_utc if plant.is_synthetic else src_ev.received_at_utc
    if plant.is_synthetic:
        local_hour = ensure_utc(evaluation_time).astimezone(ZoneInfo(plant.timezone)).hour
        tariff_name, rate = current_tariff_rate(db, local_hour, plant_id)
        est_kwh = 0.0 if measure_type == "tou_shift" else 160.0
        est_cost = round(207.0 * (rate * 0.45), 0) if measure_type == "tou_shift" else round(160.0 * rate, 0)
        value_stage = "estimated"
        benefit = f"Synthetic assumption: {est_kwh} kWh / {sym}{est_cost:,.0f}, pending M&V."
        estimate_source = f"Synthetic tariff scenario ({tariff_name} {sym}{rate}/kWh)"
    else:
        tariff_name, rate = None, None
        est_kwh, est_cost = None, None
        value_stage = "unavailable"
        benefit = "Savings unavailable until a comparable baseline and meter measurements are supplied."
        estimate_source = "Operator-reported opportunity; quantitative baseline unavailable."
    confidence = 0.9 if plant.is_synthetic else 0.0

    relevant_agents = _route_relevant_agents(
        domain="energy",
        event_type=measure_type,
        line_ids=[line_id] if line_id else [],
        is_critical=False,
    )

    existing_case, corr_reason = _find_correlatable_case(
        db,
        plant_id=plant_id,
        asset_id=asset_id,
        line_ids=[line_id] if line_id else [],
        now_utc=now_utc,
        corr_window_s=corr_s,
        is_synthetic=src_ev.is_synthetic,
        source_domain="energy",
        zone_id=line.zone_id if line else (asset.zone_id if asset else None),
    )
    if existing_case:
        _link_case_source_event(existing_case, src_ev)
        if "energy" not in (existing_case.domains_involved or []):
            existing_case.domains_involved = (existing_case.domains_involved or []) + ["energy"]
        corr_action_kind = f"en_{measure_type}"
        active_energy_action = db.scalar(
            select(WorkAction)
            .where(
                WorkAction.case_id == existing_case.id,
                WorkAction.domain == "energy",
                WorkAction.action_kind == corr_action_kind,
                WorkAction.line_id == line_id,
                WorkAction.asset_id == asset_id,
                WorkAction.status.in_(["Pending Approval", "Assigned", "In Progress"]),
            )
            .order_by(desc(WorkAction.created_at_utc))
        )
        target_digest = hashlib.sha256(f"{line_id or ''}|{asset_id or ''}".encode("utf-8")).hexdigest()[:8]
        corr_rec_id = (
            active_energy_action.recommendation_id
            if active_energy_action and active_energy_action.recommendation_id
            else f"REC-{existing_case.case_code}-EN-{measure_type.upper()}-{target_digest}-{src_ev.id[:6]}"
        )
        en_owner = _owner_name_for_role(db, "Production Line Supervisor", plant_id)
        corr_deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)
        ev_corr = create_evidence(
            db,
            case_id=existing_case.id,
            evidence_type="METER",
            source="Energy Analytics",
            description=benefit,
            unit="kWh",
            payload={
                "measure_type": measure_type,
                "line_id": line_id,
                "asset_id": asset_id,
                "est_kwh": est_kwh, "value_stage": value_stage,
                "est_cost": est_cost,
                "currency_code": plant.currency_code,
                "tariff_name": tariff_name,
                "tariff_rate": rate,
                "source_event_id": src_ev.id,
            },
            at_utc=now_utc,
        )
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=existing_case.id,
                domain="energy",
                finding_type=f"ENERGY_{measure_type.upper()}",
                title=f"Energy opportunity ({measure_type.replace('_', ' ')}) — {line_id or asset_id}",
                summary=benefit,
                severity="Medium",
                confidence=confidence,
                evidence_ids=[ev_corr.evidence_code],
                metrics={
                    "line_id": line_id,
                    "asset_id": asset_id,
                    "measure_type": measure_type,
                    "est_kwh": est_kwh, "value_stage": value_stage,
                    "est_cost": est_cost,
                    "currency_code": plant.currency_code,
                    "tariff_name": tariff_name,
                    "tariff_rate": rate,
                    "source_event_id": src_ev.id,
                },
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )
        execute_allowed_digital_tool(
            db,
            tool_name="create_pending_mv_record",
            plant_id=plant_id,
            case=existing_case,
            actor=actor,
            now_utc=now_utc,
            recommendation_id=corr_rec_id,
            params={
                "line_id": line_id,
                "asset_id": asset_id,
                "measure_type": measure_type,
                "est_kwh": est_kwh, "value_stage": value_stage,
                "est_cost": est_cost,
            },
        )
        cur_recs = list(existing_case.recommendations or [])
        existing_rec = next((r for r in cur_recs if r.get("id") == corr_rec_id), None)
        if existing_rec:
            updated_rec = dict(existing_rec)
            evidence_ids = list(updated_rec.get("evidence_ids") or [])
            if ev_corr.evidence_code not in evidence_ids:
                evidence_ids.append(ev_corr.evidence_code)
            updated_rec["evidence_ids"] = evidence_ids
            cur_recs = [updated_rec if r.get("id") == corr_rec_id else r for r in cur_recs]
        else:
            cur_recs.append(
                {
                    "id": corr_rec_id,
                    "domain": "energy",
                    "title": f"Execute {measure_type.replace('_', ' ')} on {line_id or asset_id}",
                    "reason": estimate_source,
                    "evidence_ids": [ev_corr.evidence_code],
                    "confidence": confidence,
                    "expected_benefit": benefit,
                    "risks_constraints": "Schedule/load change requires approval; M&V tracked separately.",
                    "owner_role": "Production Line Supervisor",
                    "owner_name": en_owner,
                    "deadline_utc": corr_deadline.isoformat(),
                    "approval_required": True,
                    "restricted_action_type": "schedule_change",
                    "allowed_auto_action": False,
                }
            )
            existing_case.recommendations = _validate_recommendations(cur_recs)
        if existing_rec:
            existing_case.recommendations = _validate_recommendations(cur_recs)

        if not active_energy_action:
            energy_action = _create_work_action_once(
                db,
                case_id=existing_case.id,
                domain="energy",
                action_kind=corr_action_kind,
                title=f"Execute {measure_type.replace('_', ' ')} on {line_id or asset_id}",
                description="Requires human approval for production schedule/load shift.",
                line_id=line_id,
                asset_id=asset_id,
                owner_role="Production Line Supervisor",
                owner_name=en_owner,
                requires_approval=True,
                restricted_action_type="schedule_change",
                recommendation_id=corr_rec_id,
                expected_benefit=benefit,
                risks_constraints="Requires current schedule approval and a comparable post-action M&V window.",
                confidence=confidence,
                status="Pending Approval",
                due_utc=corr_deadline,
                requester_issuer=actor.issuer,
                requester_subject=actor.subject,
                now_utc=now_utc,
            )
            active_energy_action = energy_action
        if active_energy_action.status == "Pending Approval" and not db.scalar(
            select(ApprovalRecord.id).where(
                ApprovalRecord.action_id == active_energy_action.id,
                ApprovalRecord.status.in_(["Pending", "Approved"]),
            )
        ):
            prior_plan = db.scalar(
                select(func.max(ApprovalRecord.plan_version)).where(ApprovalRecord.case_id == existing_case.id)
            ) or 0
            _create_approval_once(
                db,
                case_id=existing_case.id,
                plan_version=int(prior_plan) + 1,
                level=existing_case.approval_level,
                action_scope=f"Schedule/load change for {measure_type} ({line_id or asset_id or 'plant'})",
                restricted_action_type="schedule_change",
                required_roles=["Production Line Supervisor"],
                due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
                now_utc=now_utc,
                action_id=active_energy_action.id,
            )
        append_case_event(
            db,
            existing_case,
            event_kind="correlated",
            to_status=None,
            actor_role="Energy Agent",
            actor_name="Correlation Bus",
            summary=(
                f"Correlated energy {measure_type} finding into "
                f"{existing_case.case_code}: {corr_reason}. "
                + (
                    f"Action {active_energy_action.action_code} remains active."
                    if active_energy_action.status != "Pending Approval"
                    else f"Action {active_energy_action.action_code} is pending current human approval."
                )
            ),
            details={
                "source_event_id": src_ev.id,
                "evidence_ids": [ev_corr.evidence_code],
                "recommendation_id": corr_rec_id,
                "work_action_id": active_energy_action.id,
                "approval_required": True,
                "value_stage": "estimated",
            },
            at_utc=now_utc,
        )
        recalculate_case_impact_ledger(db, case=existing_case, now_utc=now_utc)
        _rank_and_persist_case_recovery_plan(db, case=existing_case, now_utc=now_utc, source_event_id=src_ev.id)
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="EnergyAgent",
            trigger_kind="energy_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=parent_run_id,
            source_event_id=src_ev.id,
            case_id=existing_case.id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=[ev_corr.evidence_code],
            recommendation_ids=[corr_rec_id],
            permitted_tools_used=["open_or_correlate_case", "record_evidence", "create_pending_mv_record"],
            summary=f"Correlated energy {measure_type} finding into {existing_case.case_code} ({corr_reason}).",
        )
        result = {"status": "correlated", "case_id": existing_case.id, "case_code": existing_case.case_code}
        src_ev.result_payload = result
        db.commit()
        return result

    case_id = str(uuid.uuid4())
    case_code = _next_case_code(db)
    owner_role = "Production Line Supervisor"
    owner_name = _owner_name_for_role(db, owner_role, plant_id)
    deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)

    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=False,
        severity="Medium",
        stopped_lines_count=0,
        output_loss_uph=0.0,
        max_urgency_weight=1.1,
        est_downtime_min=0,
        est_cost_exposure=est_cost,
        confidence=confidence,
        sources=[estimate_source, f"Requested scope: {line_id or asset_id}"],
    )

    case = IncidentCase(
        repeat_of_case_id=_find_recent_closed_case_for_asset(db, event=src_ev, tmap=tmap),
        id=case_id,
        case_code=case_code,
        plant_id=plant_id,
        title=f"Energy opportunity ({measure_type.replace('_', ' ')}) — {line_id or asset_id}",
        cause=f"Reported energy opportunity: {measure_type}. {benefit}",
        primary_domain="energy",
        domains_involved=relevant_agents,
        affected_zones=[line.zone_id] if line else [],
        affected_lines=[line_id] if line_id else [],
        affected_assets=[asset_id] if asset_id else [],
        severity="Medium",
        status="Detected",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=confidence,
        business_impact={
            "currency_code": plant.currency_code,
            "currency_symbol": sym,
            "energy_value_stage": value_stage,
            "energy_estimate_basis": estimate_source,
            "estimated_avoidable_kwh": est_kwh,
            "estimated_avoidable": est_cost,
            "estimated_avoidable_cost": est_cost,
            "estimated_total_exposure": est_cost,
            "output_loss_uph": 0.0,
            "is_synthetic": src_ev.is_synthetic,
        },
        owner_role=owner_role,
        owner_name=owner_name,
        ack_status="Pending",
        ack_due_utc=ensure_utc(now_utc) + timedelta(seconds=ack_sla_s),
        opened_at_utc=ensure_utc(now_utc),
        config_version=plant.config_version,
        is_synthetic=src_ev.is_synthetic,
    )
    db.add(case)
    db.flush()
    _link_case_source_event(case, src_ev)

    ev = create_evidence(
        db,
        case_id=case.id,
        evidence_type="METER",
        source="Energy Analytics",
        description=benefit,
        at_utc=now_utc,
    )
    rec_id = f"REC-{case_code}-1"
    case.recommendations = _validate_recommendations([
        {
            "id": rec_id,
            "domain": "energy",
            "title": f"Execute {measure_type.replace('_', ' ')} on {line_id or asset_id}",
            "reason": estimate_source,
            "evidence_ids": [ev.evidence_code],
            "confidence": confidence,
            "expected_benefit": benefit,
            "risks_constraints": "Schedule/load move requires human approval; savings remain Pending until comparable window verified.",
            "owner_role": owner_role,
            "owner_name": owner_name,
            "deadline_utc": deadline.isoformat(),
            "approval_required": True,
            "restricted_action_type": "schedule_change",
            "allowed_auto_action": False,
        }
    ])
    case.options_compared = [
        {
            "option": "Option A (Recommended): Shift batch / apply fix & run comparable M&V window",
            "est_downtime_min": 0,
            "est_cost_exposure": est_cost,
            "risk": "Low — subject to shift roster & supervisor approval",
            "verdict": "Recommended",
        },
        {
            "option": "Option B: Defer to next planned maintenance window",
            "est_downtime_min": 0,
            "est_cost_exposure": 0,
            "risk": "Continues peak tariff / waste spend",
            "verdict": "Deferred fallback",
        },
    ]

    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="energy",
            finding_type=f"ENERGY_{measure_type.upper()}",
            title=case.title,
            summary=benefit,
            severity="Medium",
            confidence=confidence,
            evidence_ids=[ev.evidence_code],
            metrics={"est_kwh": est_kwh, "value_stage": value_stage, "est_cost": est_cost},
            is_deterministic=True,
            created_at_utc=ensure_utc(now_utc),
        )
    )
    execute_allowed_digital_tool(
        db,
        tool_name="create_pending_mv_record",
        plant_id=plant_id,
        case=case,
        actor=actor,
        now_utc=now_utc,
        recommendation_id=rec_id,
        params={
            "line_id": line_id,
            "asset_id": asset_id,
            "measure_type": measure_type,
            "est_kwh": est_kwh, "value_stage": value_stage,
            "est_cost": est_cost,
        },
    )
    _create_work_action_once(
        db,
        case_id=case.id,
        domain="energy",
        action_kind=f"en_{measure_type}",
        title=f"Execute {measure_type.replace('_', ' ')} on {line_id or asset_id}",
        description="Requires human approval for production schedule/load shift.",
        line_id=line_id,
        asset_id=asset_id,
        owner_role=owner_role,
        owner_name=owner_name,
        requires_approval=True,
        restricted_action_type="schedule_change",
        recommendation_id=rec_id,
        expected_benefit=benefit,
        risks_constraints="Requires schedule approval & comparable M&V window",
        confidence=confidence,
        status="Pending Approval",
        due_utc=deadline,
        requester_issuer=actor.issuer,
        requester_subject=actor.subject,
        now_utc=now_utc,
    )
    _create_approval_once(
        db,
        case_id=case.id,
        plan_version=1,
        level=0,
        action_scope=f"Schedule / load change for {measure_type}",
        restricted_action_type="schedule_change",
        required_roles=["Production Line Supervisor", "Production Line Supervisor"],
        due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
        now_utc=now_utc,
    )
    append_case_event(
        db,
        case,
        event_kind="energy_triggered",
        to_status="Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Energy opportunity {case_code} opened ({prio_label}); pending M&V record created and approval requested.",
        details={"agents_invoked": relevant_agents, "evidence_used": [ev.evidence_code]},
        at_utc=now_utc,
    )
    execute_allowed_digital_tool(
        db,
        tool_name="notify_owner",
        plant_id=plant_id,
        case=case,
        actor=actor,
        now_utc=now_utc,
        recommendation_id=rec_id,
        params={
            "target_roles": [owner_role, "Production Line Supervisor"],
            "severity": "warn",
            "subject": f"[{prio_label}] {case.case_code}: {case.title}",
            "body": f"Energy opportunity awaiting approval. {benefit}",
        },
    )
    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    en_coord = record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="RecoveryCoordinator",
        trigger_kind="energy_event",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=parent_run_id,
        source_event_id=src_ev.id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[rec_id],
        permitted_tools_used=["open_or_correlate_case", "record_evidence", "create_pending_mv_record", "notify_owner"],
        summary=f"Opened energy opportunity {case.case_code} across {', '.join(relevant_agents)} (approval & M&V pending).",
    )
    for dom_ag in relevant_agents:
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name=f"{dom_ag.capitalize()}Agent",
            trigger_kind="energy_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=en_coord.id,
            source_event_id=src_ev.id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=[ev.evidence_code],
            recommendation_ids=[rec_id] if dom_ag == "energy" else [],
            permitted_tools_used=["create_pending_mv_record"] if dom_ag == "energy" else ["record_evidence"],
            summary=f"Deterministic {dom_ag} evaluation attached to {case.case_code}.",
        )
    live_bus.emit_durable(
        db,
        event_type="case_opened",
        data={"plant_id": plant_id, "case_id": case.id, "case_code": case.case_code},
        plant_id=plant_id,
        case_id=case.id,
        source_event_id=src_ev.id,
    )
    result = {"status": "case_opened", "case_id": case.id, "case_code": case.case_code}
    src_ev.result_payload = result
    db.commit()
    return result


def process_workforce_absence_event(
    db: Session,
    *,
    employee_id: str,
    reason: str,
    idempotency_key: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    source_system: str = "api_absence_event",
    planned: bool = False,
    category: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    parent_run_id: str | None = None,
) -> dict[str, Any]:
    """Unified idempotent workflow for Workforce absence & staffing gap events."""
    run_started_utc = utcnow()
    try:
        return _process_workforce_absence_event_core(
            db,
            employee_id=employee_id,
            reason=reason,
            idempotency_key=idempotency_key,
            actor=actor,
            now_utc=now_utc,
            plant_id=plant_id,
            source_system=source_system,
            planned=planned,
            category=category,
            source_metadata=source_metadata,
            parent_run_id=parent_run_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_absence_event",
            started_at_utc=run_started_utc,
            parent_run_id=parent_run_id,
            exc=exc,
            summary=f"Workforce absence event failed before completion ({type(exc).__name__}).",
        )
        raise


def _process_workforce_absence_event_core(
    db: Session,
    *,
    employee_id: str,
    reason: str,
    idempotency_key: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    source_system: str = "api_absence_event",
    planned: bool = False,
    category: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    parent_run_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> dict[str, Any]:
    run_started_utc = run_started_utc or utcnow()
    emp = db.get(Employee, employee_id)
    if not emp or emp.plant_id != plant_id or not emp.is_active:
        raise ValueError(f"Active employee '{employee_id}' not found in plant '{plant_id}'")

    plant = get_plant(db, plant_id)
    if not plant.is_synthetic and emp.is_synthetic:
        raise ValueError(f"Employee '{employee_id}' is synthetic and cannot be used for live-plant absence processing.")
    sym = plant.currency_symbol or "₹"
    tmap = get_threshold_map(db, plant_id)
    corr_s = int(get_num_config(tmap, "correlation_window", 1800.0))
    ack_sla_s = int(get_num_config(tmap, "sla_ownership_ack", 300.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    exec_sla_s = int(get_num_config(tmap, "sla_execution", 3600.0))

    src_ev, dup_resp = _check_idempotency_and_record_source(
        db,
        plant_id=plant_id,
        idempotency_key=idempotency_key,
        source_domain="workforce",
        event_type="WORKFORCE_ABSENCE",
        asset_id=None,
        line_id=emp.line_id,
        zone_id=None,
        employee_id=emp.id,
        now_utc=now_utc,
        config_version=plant.config_version,
        payload={
            "employee_id": employee_id,
            "reason": reason,
            "source_system": source_system,
            "planned": planned,
            "category": category,
            **(source_metadata or {}),
        },
    )
    if dup_resp is not None or src_ev is None:
        return dup_resp or {"status": "suppressed_duplicate"}

    if planned:
        emp.on_leave = True
    else:
        emp.absent = True
    line = db.get(ProductionLine, emp.line_id) if emp.line_id else None
    src_ev.zone_id = line.zone_id if line else None

    abs_rec = db.scalar(
        select(WorkforceAbsenceRecord).where(
            WorkforceAbsenceRecord.plant_id == plant_id,
            WorkforceAbsenceRecord.idempotency_key == idempotency_key,
        )
    )
    if not abs_rec:
        lower_r = reason.lower()
        abs_category = category or (
            "annual_leave"
            if planned
            else "sick_leave"
            if "sick" in lower_r
            else "emergency_leave"
            if "emerg" in lower_r
            else "no_show"
        )
        abs_rec = WorkforceAbsenceRecord(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            employee_id=emp.id,
            vendor_id=emp.vendor_id,
            shift_id=emp.shift_id,
            line_id=emp.line_id,
            employment_type=emp.employment_type or "direct",
            absence_date_utc=ensure_utc(now_utc),
            category=abs_category,
            planned=planned,
            reason=reason,
            source_system=source_system,
            idempotency_key=idempotency_key,
            is_synthetic=src_ev.is_synthetic,
        )
        db.add(abs_rec)
        db.flush()
    emp_skill_rows = db.scalars(
        select(EmployeeSkill).where(EmployeeSkill.employee_id == emp.id)
    ).all()
    primary_skill = next((s.skill_name for s in emp_skill_rows if s.skill_name != "LOTO"), None)
    skill = primary_skill or (
        "CNC Operation"
        if emp.line_id == "LN-A"
        else "Assembly"
        if emp.line_id == "LN-B"
        else "Packaging"
        if emp.line_id == "LN-C"
        else "Mechanical"
    )
    eligible, excluded = evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=emp.shift_id,
        target_line_id=emp.line_id,
        need_loto=False,
        persist=False,
        plant_id=plant_id,
    )
    chosen = eligible[0] if eligible else None

    existing_case, corr_reason = _find_correlatable_case(
        db,
        plant_id=plant_id,
        asset_id=None,
        line_ids=[emp.line_id] if emp.line_id else [],
        now_utc=now_utc,
        corr_window_s=corr_s,
        is_synthetic=src_ev.is_synthetic,
        source_domain="workforce",
        zone_id=line.zone_id if line else None,
    )
    if existing_case:
        _link_case_source_event(existing_case, src_ev)
        abs_rec.case_id = existing_case.id
        existing_case.domains_involved = list(dict.fromkeys([*(existing_case.domains_involved or []), "workforce"]))
        existing_case.affected_zones = list(dict.fromkeys([*(existing_case.affected_zones or []), *([line.zone_id] if line else [])]))
        existing_case.affected_lines = list(dict.fromkeys([*(existing_case.affected_lines or []), *([emp.line_id] if emp.line_id else [])]))
        eligible, excluded = evaluate_workforce_candidates(
            db,
            required_skill=skill,
            target_shift=emp.shift_id,
            target_line_id=emp.line_id,
            need_loto=False,
            case_id=existing_case.id,
            request_type="ABSENCE_COVER",
            persist=True,
            plant_id=plant_id,
        )
        chosen = eligible[0] if eligible else None
        staffing_risk = assess_workforce_staffing_risk(
            db,
            plant_id=plant_id,
            now_utc=now_utc,
            shift_id=emp.shift_id,
            line_id=emp.line_id,
            required_skill=skill,
            case_id=existing_case.id,
        )
        vendor_opt = next(
            (option for option in staffing_risk.get("recommended_options", []) if option.get("option_type") == "vendor_standby_dispatch"),
            None,
        )
        roster_max_age = (LIVE_WORKFORCE_ROSTER_MAX_AGE_SECONDS if plant.is_synthetic else
                          get_num_config(tmap, "workforce_roster_max_age_seconds", 0))
        roster_import_at = db.scalar(
            select(AuditEvent.created_at_utc)
            .where(AuditEvent.plant_id == plant_id, AuditEvent.kind == "workforce_roster_import")
            .order_by(desc(AuditEvent.created_at_utc))
            .limit(1)
        )
        roster_age_seconds = (
            (ensure_utc(utcnow()) - ensure_utc(roster_import_at)).total_seconds()
            if roster_import_at else None
        )
        roster_fresh = plant.is_synthetic or bool(
            roster_age_seconds is not None
            and -30 <= roster_age_seconds <= roster_max_age
        )
        selected_employee_id = chosen.employee_id if chosen and roster_fresh else None
        estimated_cover_cost = chosen.est_ot_cost if chosen and roster_fresh else None
        ev_roster = create_evidence(
            db,
            case_id=existing_case.id,
            evidence_type="ROSTER",
            source=f"{source_system} workforce roster",
            description=(
                f"Absence {abs_rec.id} for {emp.id}; {len(eligible)} eligible and {len(excluded)} excluded for {skill}; "
                f"roster {'fresh' if roster_fresh else 'stale or unavailable'}"
            ),
            quality_flag="good" if roster_fresh else "unverified",
            payload={
                "source_event_id": src_ev.id,
                "absence_record_id": abs_rec.id,
                "employee_id": emp.id,
                "line_id": emp.line_id,
                "zone_id": line.zone_id if line else None,
                "shift_id": emp.shift_id,
                "event_ts_utc": ensure_utc(now_utc).isoformat(),
                "roster_import_at_utc": ensure_utc(roster_import_at).isoformat() if roster_import_at else None,
                "roster_age_seconds": round(roster_age_seconds, 1) if roster_age_seconds is not None else None,
                "max_roster_age_seconds": roster_max_age,
                "required_skill": skill,
                "eligible_count": len(eligible),
                "excluded_count": len(excluded),
                "selected_employee_id": selected_employee_id,
                "eligible_reasons": chosen.reasons if chosen and roster_fresh else [],
                "excluded_reasons": [reason for candidate in excluded for reason in candidate.excluded_reasons],
                "staffing_risk": staffing_risk,
                "vendor_option": vendor_opt,
                "estimated_cover_cost": estimated_cover_cost,
                "currency_code": plant.currency_code if estimated_cover_cost is not None else None,
                "value_stage": "estimated" if estimated_cover_cost is not None else "unavailable",
            },
            at_utc=now_utc,
        )
        _acquire_xact_lock(
            db,
            "workforce_absence_cover",
            f"{existing_case.id}:{emp.line_id or emp.department}:{selected_employee_id or 'unfilled'}",
        )
        action_kind = "wf_replace"
        active_cover_action = db.scalar(
            select(WorkAction)
            .where(
                WorkAction.case_id == existing_case.id,
                WorkAction.domain == "workforce",
                WorkAction.action_kind == action_kind,
                WorkAction.line_id == emp.line_id,
                WorkAction.employee_id == selected_employee_id,
                WorkAction.status.in_(["Pending Approval", "Assigned", "In Progress"]),
            )
            .order_by(desc(WorkAction.created_at_utc))
        )
        absence_digest = hashlib.sha256(abs_rec.id.encode("utf-8")).hexdigest()[:8]
        # Keep the absence recommendation event-specific; reused actions retain their original binding.
        recommendation_id = f"REC-{existing_case.case_code}-WFA-{absence_digest}"
        action_restricted_type = (
            active_cover_action.restricted_action_type
            if active_cover_action
            else chosen.restricted_action_type if chosen and roster_fresh and chosen.requires_approval else None
        )
        action_requires_approval = (
            active_cover_action.requires_approval
            if active_cover_action
            else bool(chosen and roster_fresh and chosen.requires_approval)
        )
        deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)
        recommendation = {
            "id": recommendation_id,
            "domain": "workforce",
            "title": (
                f"Deploy {chosen.name} ({chosen.employee_id}) to {emp.line_id or emp.department}"
                if chosen and roster_fresh
                else f"Escalate coverage gap on {emp.line_id or emp.department}"
            ),
            "reason": (
                "; ".join(chosen.reasons)
                if chosen and roster_fresh
                else f"No current eligible {skill} candidate can be confirmed; "
                     f"roster status is {'fresh' if roster_fresh else 'stale or unavailable'} and the event remains advisory."
            ),
            "evidence_ids": [ev_roster.evidence_code],
            "confidence": derive_confidence(
                [{"measured": roster_fresh, "quality": "good" if roster_fresh else "stale"}],
                is_synthetic=plant.is_synthetic,
            )[0],
            "expected_benefit": (
                f"Addresses the staffing gap on {emp.line_id or emp.department}; estimated cover cost "
                f"{sym}{estimated_cover_cost:,.2f} (not actual payroll cost)."
                if estimated_cover_cost is not None
                else f"Routes the unfilled {skill} gap to the Workforce Coordinator; no cost estimate is available."
            ),
            "risks_constraints": (
                "No HRMS/VMS write or employee reassignment occurs automatically. Current roster, skill, certification, rest, "
                "availability, and approval policy are rechecked before restricted work."
            ),
            "owner_role": "Workforce Coordinator",
            "owner_name": _owner_name_for_role(db, "Workforce Coordinator", plant_id),
            "deadline_utc": deadline.isoformat(),
            "approval_required": action_requires_approval,
            "restricted_action_type": action_restricted_type,
            "allowed_auto_action": False,
        }
        current_recs = list(existing_case.recommendations or [])
        existing_rec = next((row for row in current_recs if row.get("id") == recommendation_id), None)
        if existing_rec:
            refreshed = dict(existing_rec)
            refreshed["evidence_ids"] = list(dict.fromkeys([*(refreshed.get("evidence_ids") or []), ev_roster.evidence_code]))
            refreshed["reason"] = recommendation["reason"]
            current_recs = [refreshed if row.get("id") == recommendation_id else row for row in current_recs]
        else:
            current_recs.append(recommendation)
        if active_cover_action is None:
            rec_conf_val = recommendation.get("confidence")
            rec_conf = float(rec_conf_val) if isinstance(rec_conf_val, (int, float)) else None
            active_cover_action = _create_work_action_once(
                db,
                case_id=existing_case.id,
                domain="workforce",
                action_kind=action_kind,
                title=str(recommendation["title"]),
                description=(
                    str(recommendation["reason"])
                    + " This is a tracked, advisory work assignment; staffing systems are not changed by SmartPlant."
                ),
                line_id=emp.line_id,
                employee_id=selected_employee_id,
                required_skill_code=skill if selected_employee_id and not plant.is_synthetic else None,
                requires_loto=False if selected_employee_id and not plant.is_synthetic else None,
                owner_role="Workforce Coordinator",
                owner_name=_owner_name_for_role(db, "Workforce Coordinator", plant_id),
                requires_approval=action_requires_approval,
                restricted_action_type=action_restricted_type,
                recommendation_id=recommendation_id,
                expected_benefit=str(recommendation["expected_benefit"]) if recommendation.get("expected_benefit") is not None else None,
                risks_constraints=str(recommendation["risks_constraints"]) if recommendation.get("risks_constraints") is not None else None,
                confidence=rec_conf,
                status="Pending Approval" if action_requires_approval else "Assigned",
                due_utc=deadline,
                requester_issuer=actor.issuer,
                requester_subject=actor.subject,
                now_utc=now_utc,
            )
        approval = None
        if active_cover_action.requires_approval:
            approval = db.scalar(
                select(ApprovalRecord)
                .where(
                    ApprovalRecord.action_id == active_cover_action.id,
                    ApprovalRecord.status.in_(["Pending", "Approved"]),
                )
                .order_by(desc(ApprovalRecord.created_at_utc))
            )
            if approval is None:
                plan_version = int(db.scalar(select(func.max(ApprovalRecord.plan_version)).where(ApprovalRecord.case_id == existing_case.id)) or 0) + 1
                approval = _create_approval_once(
                    db,
                    case_id=existing_case.id,
                    plan_version=plan_version,
                    level=existing_case.approval_level,
                    action_scope=f"Absence cover {emp.line_id or emp.department} ({abs_rec.id[:8]})",
                    restricted_action_type=active_cover_action.restricted_action_type or "",
                    required_roles=["Workforce Coordinator", "Production Line Supervisor"],
                    due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
                    now_utc=now_utc,
                    action_id=active_cover_action.id,
                )
        existing_case.recommendations = _validate_recommendations(current_recs)
        existing_case.options_compared = [
            *(existing_case.options_compared or []),
            {
                "option": recommendation["title"],
                "est_downtime_min": 0 if chosen and roster_fresh else 30,
                "est_cost_exposure": estimated_cover_cost,
                "value_stage": "estimated" if estimated_cover_cost is not None else "unavailable",
                "source_event_id": src_ev.id,
                "risk": recommendation["risks_constraints"],
                "verdict": "Approval required" if action_requires_approval else "Assigned for human follow-through",
            },
        ]
        bi = dict(existing_case.business_impact or {})
        bi["workforce_latest_assessment"] = {
            "source_event_id": src_ev.id,
            "absence_record_id": abs_rec.id,
            "event_ts_utc": ensure_utc(now_utc).isoformat(),
            "roster_import_at_utc": ensure_utc(roster_import_at).isoformat() if roster_import_at else None,
            "roster_age_seconds": round(roster_age_seconds, 1) if roster_age_seconds is not None else None,
            "roster_fresh": roster_fresh,
            "eligible_count": len(eligible),
            "excluded_count": len(excluded),
            "risk_level": staffing_risk.get("risk_level"),
            "risk_score": staffing_risk.get("risk_score"),
            "estimated_cover_cost": estimated_cover_cost,
            "value_stage": "estimated" if estimated_cover_cost is not None else "unavailable",
            "currency_code": plant.currency_code if estimated_cover_cost is not None else None,
        }
        existing_case.business_impact = bi
        db.add(
            AgentFinding(
                id=str(uuid.uuid4()),
                case_id=existing_case.id,
                domain="workforce",
                finding_type="WORKFORCE_ABSENCE_CORRELATED",
                title=f"Absence coverage reassessment — {emp.id} ({emp.line_id or emp.department})",
                summary=(
                    f"Absence {abs_rec.id} recorded for {emp.id}; staffing risk {staffing_risk.get('risk_level')} "
                    f"({staffing_risk.get('risk_score')}/100); {len(eligible)} current candidate(s) eligible."
                ),
                severity="High" if staffing_risk.get("risk_level") == "high" else "Medium",
                confidence=recommendation["confidence"] if recommendation["confidence"] is not None else 0.0,
                evidence_ids=[ev_roster.evidence_code],
                metrics={
                    "source_event_id": src_ev.id,
                    "absence_record_id": abs_rec.id,
                    "employee_id": emp.id,
                    "line_id": emp.line_id,
                    "zone_id": line.zone_id if line else None,
                    "shift_id": emp.shift_id,
                    "event_ts_utc": ensure_utc(now_utc).isoformat(),
                    "required_skill": skill,
                    "selected_employee_id": chosen.employee_id if chosen and roster_fresh else None,
                    "eligible_count": len(eligible),
                    "excluded_count": len(excluded),
                    "roster_fresh": roster_fresh,
                    "roster_age_seconds": round(roster_age_seconds, 1) if roster_age_seconds is not None else None,
                    "staffing_risk_level": staffing_risk.get("risk_level"),
                    "staffing_risk_score": staffing_risk.get("risk_score"),
                    "vendor_headroom_count": staffing_risk.get("metrics_window", {}).get("vendor_headroom_count", 0),
                    "estimated_cover_cost": estimated_cover_cost,
                    "value_stage": "estimated" if estimated_cover_cost is not None else "unavailable",
                },
                is_deterministic=True,
                created_at_utc=ensure_utc(now_utc),
            )
        )
        append_case_event(
            db,
            existing_case,
            event_kind="correlated",
            to_status=None,
            actor_role="Workforce Agent",
            actor_name="Correlation Bus",
            summary=(
                f"Correlated {emp.id} absence into {existing_case.case_code}: {corr_reason}. "
                f"Coverage action {active_cover_action.action_code} remains {active_cover_action.status}; "
                "no staffing-system write was performed."
            ),
            details={
                "source_event_id": src_ev.id,
                "absence_record_id": abs_rec.id,
                "evidence_ids": [ev_roster.evidence_code],
                "recommendation_id": recommendation_id,
                "work_action_id": active_cover_action.id,
                "approval_id": approval.id if approval else None,
                "approval_required": active_cover_action.requires_approval,
                "roster_fresh": roster_fresh,
                "correlation_reason": corr_reason,
                "staffing_risk": staffing_risk,
                "vendor_option": vendor_opt,
            },
            at_utc=now_utc,
        )
        log_audit(
            db,
            plant_id=plant_id,
            case_id=existing_case.id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            actor_issuer=actor.issuer,
            actor_subject=actor.subject,
            kind="workforce_absence_correlated",
            message=f"Absence {abs_rec.id} and source event {src_ev.id} correlated to {existing_case.case_code}.",
            details={
                "work_action_id": active_cover_action.id,
                "recommendation_id": recommendation_id,
                "approval_id": approval.id if approval else None,
                "evidence_id": ev_roster.evidence_code,
            },
            at_utc=now_utc,
        )
        execute_allowed_digital_tool(
            db,
            tool_name="notify_owner",
            plant_id=plant_id,
            case=existing_case,
            actor=actor,
            now_utc=now_utc,
            recommendation_id=recommendation_id,
            params={
                "target_roles": ["Workforce Coordinator", "Production Line Supervisor"],
                "severity": "warn",
                "subject": f"[{existing_case.priority_rank_label}] {existing_case.case_code}: Absence cover {emp.id} ({abs_rec.id[:8]})",
                "body": (
                    f"Absence {abs_rec.id} recorded for {emp.id}; candidate roster is "
                    f"{'fresh' if roster_fresh else 'unverified'}. Action {active_cover_action.action_code} is {active_cover_action.status}."
                ),
            },
        )
        recalculate_case_impact_ledger(db, case=existing_case, now_utc=now_utc)
        _rank_and_persist_case_recovery_plan(db, case=existing_case, now_utc=now_utc, source_event_id=src_ev.id)
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_absence_event",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=parent_run_id,
            source_event_id=src_ev.id,
            case_id=existing_case.id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=[ev_roster.evidence_code],
            recommendation_ids=[recommendation_id],
            permitted_tools_used=["open_or_correlate_case", "record_evidence", "notify_owner"],
            summary=f"Reassessed absence {emp.id} on {existing_case.case_code}; action {active_cover_action.action_code} tracked without HRMS/VMS writes.",
        )
        live_bus.emit_durable(
            db,
            event_type="case_updated",
            data={"plant_id": plant_id, "case_id": existing_case.id, "case_code": existing_case.case_code},
            plant_id=plant_id,
            case_id=existing_case.id,
            source_event_id=src_ev.id,
        )
        result = {"status": "correlated", "case_id": existing_case.id, "case_code": existing_case.case_code}
        src_ev.result_payload = result
        db.commit()
        return result

    case_id = str(uuid.uuid4())
    case_code = _next_case_code(db)
    owner_role = "Workforce Coordinator"
    owner_name = _owner_name_for_role(db, owner_role, plant_id)
    deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)
    est_cost = chosen.est_ot_cost if chosen else (round(8.0 * plant.overtime_hourly_rate, 0) if plant.is_synthetic else None)

    cost_description = f"estimated staffing cost {sym}{est_cost:,.0f}" if est_cost is not None else "staffing cost unavailable"

    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=False,
        severity="Medium",
        stopped_lines_count=0,
        output_loss_uph=12.0 if line else 0.0,
        max_urgency_weight=1.3,
        est_downtime_min=15,
        est_cost_exposure=est_cost,
        confidence=derive_confidence(
            [{"measured": bool(src_ev.id), "quality": "good"}],
            is_synthetic=src_ev.is_synthetic,
        )[0],
        sources=[f"Roster shift {emp.shift_id}", f"Absence {emp.id}"],
    )

    case = IncidentCase(
        id=case_id,
        case_code=case_code,
        plant_id=plant_id,
        title=f"Workforce staffing gap — {emp.line_id or emp.department} ({emp.id} absent)",
        cause=f"{emp.name} ({emp.role}) reported absent: {reason}",
        primary_domain="workforce",
        domains_involved=["workforce"],
        affected_zones=[line.zone_id] if line else [],
        affected_lines=[emp.line_id] if emp.line_id else [],
        affected_assets=[],
        severity="Medium",
        status="Detected",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=derive_confidence(
            [{"measured": bool(src_ev.id), "quality": "good"}],
            is_synthetic=src_ev.is_synthetic,
        )[0],
        business_impact={
            "currency_code": plant.currency_code,
            "currency_symbol": sym,
            "staffing_gap": 1,
            "output_loss_uph": 12.0 if line else 0.0,
            "estimated_total_exposure": est_cost,
            "is_synthetic": src_ev.is_synthetic,
        },
        owner_role=owner_role,
        owner_name=owner_name,
        ack_status="Pending",
        ack_due_utc=ensure_utc(now_utc) + timedelta(seconds=ack_sla_s),
        opened_at_utc=ensure_utc(now_utc),
        config_version=plant.config_version,
        is_synthetic=src_ev.is_synthetic,
    )
    db.add(case)
    db.flush()
    _link_case_source_event(case, src_ev)
    abs_rec.case_id = case.id

    staffing_risk = assess_workforce_staffing_risk(
        db,
        plant_id=plant_id,
        now_utc=now_utc,
        shift_id=emp.shift_id,
        line_id=emp.line_id,
        required_skill=skill,
        case_id=case.id,
    )

    evaluate_workforce_candidates(
        db,
        required_skill=skill,
        target_shift=emp.shift_id,
        target_line_id=emp.line_id,
        need_loto=False,
        case_id=case.id,
        request_type="ABSENCE_COVER",
        persist=True,
        plant_id=plant_id,
    )
    ev = create_evidence(
        db,
        case_id=case.id,
        evidence_type="ROSTER",
        source=f"Roster {emp.shift_id}",
        description=f"{len(eligible)} eligible / {len(excluded)} excluded candidates evaluated for {skill}",
        at_utc=now_utc,
    )
    rec_id = f"REC-{case_code}-1"
    restricted_type = (chosen.restricted_action_type or "reassignment") if chosen else "reassignment"
    roster_fresh = _roster_import_is_current(db, plant, get_num_config(tmap, "workforce_roster_max_age_seconds", 0))
    case.recommendations = _validate_recommendations([
        {
            "id": rec_id,
            "domain": "workforce",
            "title": f"Deploy {chosen.name} ({chosen.employee_id}) to {emp.line_id or emp.department}" if chosen else "Escalate unfilled shift gap",
            "reason": "; ".join(chosen.reasons) if chosen else f"No eligible {skill} candidate met rest/OT/cert rules",
            "evidence_ids": [ev.evidence_code],
            "confidence": derive_confidence(
                [{"measured": bool(chosen and roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                is_synthetic=plant.is_synthetic,
            )[0],
            "expected_benefit": f"Eliminates staffing gap on {emp.line_id or emp.department} ({cost_description})",
            "risks_constraints": "Overtime, shift moves, and reassignments require manager approval.",
            "owner_role": owner_role,
            "owner_name": owner_name,
            "deadline_utc": deadline.isoformat(),
            "approval_required": True,
            "restricted_action_type": restricted_type,
            "allowed_auto_action": False,
        }
    ])
    vendor_opt = next((o for o in staffing_risk.get("recommended_options", []) if o.get("option_type") == "vendor_standby_dispatch"), None)
    compared_list: list[dict[str, Any]] = [
        {
            "option": f"Option A (Recommended): Deploy {chosen.name}" if chosen else "Option A: Escalate to Plant Manager",
            "est_downtime_min": 0 if chosen else 30,
            "est_cost_exposure": est_cost,
            "risk": "Low — passes rest, cert, and OT cap rules",
            "verdict": "Recommended",
        },
        {
            "option": "Option B: Run line at reduced crew capacity",
            "est_downtime_min": 15,
            "est_cost_exposure": None,
            "risk": "Reduces throughput and delays active orders",
            "verdict": "Fallback",
        },
    ]
    if vendor_opt:
        compared_list.append(
            {
                "option": f"Option C: Vendor standby call-off ({vendor_opt['vendor_name']})",
                "est_downtime_min": 15,
                "est_cost_exposure": est_cost,
                "risk": f"{vendor_opt['constraints_and_risks']}",
                "verdict": "Standby (Approval Required)",
            }
        )
    case.options_compared = compared_list

    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="workforce",
            finding_type="STAFFING_GAP_COVER",
            title=case.title,
            summary=case.recommendations[0]["reason"],
            severity="High" if staffing_risk.get("risk_level") == "high" else "Medium",
            confidence=derive_confidence(
                [{"measured": bool(ev.evidence_code), "quality": "good"}],
                is_synthetic=plant.is_synthetic,
            )[0],
            evidence_ids=[ev.evidence_code],
            metrics={
                "eligible": len(eligible),
                "excluded": len(excluded),
                "chosen": chosen.employee_id if chosen else None,
                "staffing_risk_level": staffing_risk.get("risk_level"),
                "staffing_risk_score": staffing_risk.get("risk_score"),
                "unplanned_absences_30d": staffing_risk.get("metrics_window", {}).get("unplanned_absences_30d", 0),
                "separations_90d": staffing_risk.get("metrics_window", {}).get("separations_90d", 0),
                "confidence_basis": derive_confidence(
                    [{"measured": bool(ev.evidence_code), "quality": "good"}],
                    is_synthetic=plant.is_synthetic,
                )[1],
            },
            is_deterministic=True,
            created_at_utc=ensure_utc(now_utc),
        )
    )
    _create_work_action_once(
        db,
        case_id=case.id,
        domain="workforce",
        action_kind="wf_replace",
        title=case.recommendations[0]["title"],
        description=case.recommendations[0]["reason"],
        line_id=emp.line_id,
        employee_id=chosen.employee_id if chosen else None,
        required_skill_code=skill if chosen and not plant.is_synthetic else None,
        requires_loto=False if chosen and not plant.is_synthetic else None,
        owner_role=owner_role,
        owner_name=owner_name,
        requires_approval=True,
        restricted_action_type=restricted_type,
        recommendation_id=rec_id,
        expected_benefit=case.recommendations[0]["expected_benefit"],
        risks_constraints=case.recommendations[0]["risks_constraints"],
        confidence=derive_confidence(
            [{"measured": bool(src_ev.id), "quality": "good"}],
            is_synthetic=src_ev.is_synthetic,
        )[0],
        status="Pending Approval",
        due_utc=deadline,
        requester_issuer=actor.issuer,
        requester_subject=actor.subject,
        now_utc=now_utc,
    )
    _create_approval_once(
        db,
        case_id=case.id,
        plan_version=1,
        level=0,
        action_scope=f"Approve {restricted_type} for {emp.line_id or emp.department} cover",
        restricted_action_type=restricted_type,
        required_roles=["Workforce Coordinator", "Production Line Supervisor"],
        due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
        now_utc=now_utc,
    )
    append_case_event(
        db,
        case,
        event_kind="workforce_absence",
        to_status="Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Absence logged for {emp.id}; {len(eligible)} eligible / {len(excluded)} excluded candidates evaluated.",
        details={"agents_invoked": ["workforce"], "evidence_used": [ev.evidence_code]},
        at_utc=now_utc,
    )
    execute_allowed_digital_tool(
        db,
        tool_name="notify_owner",
        plant_id=plant_id,
        case=case,
        actor=actor,
        now_utc=now_utc,
        recommendation_id=rec_id,
        params={
            "target_roles": [owner_role, "Production Line Supervisor"],
            "severity": "warn",
            "subject": f"[{prio_label}] {case.case_code}: {case.title}",
            "body": f"Workforce cover request awaiting approval ({len(eligible)} eligible).",
        },
    )
    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    wf_coord = record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="RecoveryCoordinator",
        trigger_kind="workforce_absence_event",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=parent_run_id,
        source_event_id=src_ev.id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[rec_id],
        permitted_tools_used=["open_or_correlate_case", "record_evidence", "notify_owner"],
        summary=f"Opened staffing case {case.case_code} for {emp.id} absence; approval required for cover.",
    )
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="WorkforceAgent",
        trigger_kind="workforce_absence_event",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=wf_coord.id,
        source_event_id=src_ev.id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[rec_id],
        permitted_tools_used=["record_evidence"],
        summary=f"Evaluated {len(eligible)} eligible / {len(excluded)} excluded candidates for {emp.id} cover.",
    )
    live_bus.emit_durable(
        db,
        event_type="case_opened",
        data={"plant_id": plant_id, "case_id": case.id, "case_code": case.case_code},
        plant_id=plant_id,
        case_id=case.id,
        source_event_id=src_ev.id,
    )
    result = {"status": "case_opened", "case_id": case.id, "case_code": case.case_code}
    src_ev.result_payload = result
    db.commit()
    return result


def _infer_workforce_skill_for_employee(db: Session, emp: Employee, plant_id: str) -> str:
    emp_skill_rows = db.scalars(select(EmployeeSkill).where(EmployeeSkill.employee_id == emp.id)).all()
    primary = next((canonical_skill_code(s.skill_name) for s in emp_skill_rows if canonical_skill_code(s.skill_name) != "LOTO"), None)
    if primary:
        return primary
    if not get_plant(db, plant_id).is_synthetic:
        raise MissingPlantConfiguration(plant_id, f"employee_skill:{emp.id}")
    if emp.line_id == "LN-A":
        return "CNC Operation"
    if emp.line_id == "LN-B":
        return "Assembly"
    if emp.line_id == "LN-C":
        return "Packaging"
    if plant_id == "PL-02":
        return "Press Operation"
    return "Mechanical"


def _workforce_payload_hash(plant_id: str, payload: WorkforceChangeEventRequest, event_ts: datetime) -> str:
    canonical = {
        "plant_id": plant_id,
        "source_system": payload.source_system.strip(),
        "event_type": payload.event_type,
        "employee_id": payload.employee_id,
        "vendor_id": payload.vendor_id,
        "reason": payload.reason.strip(),
        "category": payload.category,
        "planned": payload.planned,
        "voluntary": payload.voluntary,
        "new_contract_headcount_cap": payload.new_contract_headcount_cap,
        "new_active_status": payload.new_active_status,
        "event_ts_utc": event_ts.isoformat(),
        "source_id": payload.source_id or payload.source_system,
        "source_sequence": payload.source_sequence,
        "schema_version": payload.schema_version,
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()


def process_workforce_change_event(
    db: Session,
    *,
    payload: WorkforceChangeEventRequest,
    actor: ActorContext,
    default_now_utc: datetime,
    plant_id: str = "PL-01",
) -> dict[str, Any]:
    """
    Atomic, concurrency-safe, threshold-gated workforce change event pipeline for:
    - absence
    - separation (attrition)
    - vendor_capacity_change
    - return_from_absence
    - vendor_recovery

    Keeps all HRMS/VMS integrations advisory/read-only (external_writes=False) and excludes gender.
    """
    run_started_utc = utcnow()
    try:
        return _process_workforce_change_event_core(
            db,
            payload=payload,
            actor=actor,
            default_now_utc=default_now_utc,
            plant_id=plant_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=run_started_utc,
            exc=exc,
            summary=f"Workforce change event '{payload.event_type}' failed validation or policy checks.",
        )
        raise


def _process_workforce_change_event_core(
    db: Session,
    *,
    payload: WorkforceChangeEventRequest,
    actor: ActorContext,
    default_now_utc: datetime,
    plant_id: str = "PL-01",
    run_started_utc: datetime | None = None,
) -> dict[str, Any]:
    """Internal implementation of process_workforce_change_event with durable trace capture."""
    started_utc = run_started_utc or utcnow()
    plant = get_plant(db, plant_id)
    sym = plant.currency_symbol or "₹"
    if payload.event_ts_utc.tzinfo is None or payload.event_ts_utc.utcoffset() is None:
        raise ValueError("event_ts_utc must include an explicit timezone offset (e.g. 'Z' or '+05:30').")
    event_ts = ensure_utc(payload.event_ts_utc)
    req_source = payload.source_system.strip()
    if not req_source:
        raise ValueError("source_system must be non-empty.")

    tmap = get_threshold_map(db, plant_id)
    corr_s = int(get_num_config(tmap, "correlation_window", 1800.0))
    ack_sla_s = int(get_num_config(tmap, "sla_ownership_ack", 300.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    exec_sla_s = int(get_num_config(tmap, "sla_execution", 3600.0))
    max_future_skew_s = int(get_num_config(tmap, "workforce_max_future_skew_s", 300.0))

    # Do not silently guess a correction policy
    if payload.is_correction or payload.supersedes_idempotency_key:
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="workforce_correction_rejected",
            message=(
                f"Rejected explicit correction/supersede request for key '{payload.idempotency_key}' from '{req_source}': "
                "no customer reconciliation/correction policy is configured."
            ),
            details={"idempotency_key": payload.idempotency_key, "supersedes": payload.supersedes_idempotency_key},
            at_utc=event_ts,
        )
        db.commit()
        raise ValueError(
            "Explicit event corrections/reversals are not auto-applied without a configured HRMS/VMS reconciliation policy."
        )

    # Reject future-dated timestamps beyond configured clock skew
    ref_ceiling = max(ensure_utc(utcnow()), ensure_utc(default_now_utc)) + timedelta(seconds=max_future_skew_s)
    if event_ts > ref_ceiling:
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="workforce_event_future_ts",
            message=(
                f"Rejected future workforce event '{payload.idempotency_key}' ({event_ts.isoformat()}) from '{req_source}' "
                f"(exceeds {max_future_skew_s}s allowed clock skew)."
            ),
            details={"event_ts_utc": event_ts.isoformat(), "allowed_ceiling_utc": ref_ceiling.isoformat()},
            at_utc=ensure_utc(utcnow()),
        )
        db.commit()
        raise ValueError(
            f"Future event_ts_utc '{event_ts.isoformat()}' exceeds allowed {max_future_skew_s}s clock skew."
        )

    if payload.event_type in {"absence", "separation", "return_from_absence"} and not payload.employee_id:
        raise ValueError(f"employee_id is required for workforce '{payload.event_type}' events.")
    if payload.event_type in {"vendor_capacity_change", "vendor_recovery"}:
        if not payload.vendor_id:
            raise ValueError(f"vendor_id is required for '{payload.event_type}' events.")
        if payload.new_contract_headcount_cap is None and payload.new_active_status is None:
            raise ValueError(f"Provide new_contract_headcount_cap and/or new_active_status for {payload.event_type}.")
        if payload.event_type == "vendor_recovery" and payload.new_active_status is False:
            raise ValueError("vendor_recovery cannot deactivate a vendor; use vendor_capacity_change.")

    is_recovery = payload.event_type in {"return_from_absence", "vendor_recovery"}

    req_hash = _workforce_payload_hash(plant_id, payload, event_ts)

    # 1. Serialize source sequence and idempotency checks before workforce state mutation.
    source_id = payload.source_id or req_source
    _acquire_xact_lock(db, "source_event", f"{plant_id}:workforce:{payload.idempotency_key}")
    if payload.source_sequence is not None:
        _acquire_xact_lock(db, "source_stream", f"{plant_id}:workforce:{source_id}")
    prior_ev = db.scalar(
        select(SourceEvent)
        .where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.idempotency_key == payload.idempotency_key,
            SourceEvent.source_domain == "workforce",
            SourceEvent.claims_idempotency_key.is_(True),
        )
        .order_by(desc(SourceEvent.occurred_at_utc))
    )
    if prior_ev:
        prior_meta = prior_ev.payload or {}
        prior_source = prior_meta.get("source_system")
        prior_hash = prior_meta.get("payload_hash")
        if prior_source == req_source and prior_hash == req_hash:
            orig = dict(prior_meta.get("original_response") or {})
            orig_outcome = orig.get("outcome") or prior_meta.get("outcome") or "applied"
            orig.update(
                {
                    "outcome": "duplicate",
                    "status": "duplicate",
                    "original_outcome": orig_outcome,
                    "duplicate_of": prior_ev.id,
                    "event_type": payload.event_type,
                    "source_system": req_source,
                    "event_ts_utc": event_ts.isoformat(),
                    "case_id": orig.get("case_id", prior_ev.case_id),
                    "threshold_crossed": bool(orig.get("threshold_crossed", False)),
                    "advisory_only": True,
                    "external_writes": False,
                }
            )
            db.rollback()
            return orig

        # Reuse of idempotency_key with different source or payload -> explicit conflict + AuditEvent
        conflict_msg = (
            f"Conflict on key '{payload.idempotency_key}' in plant '{plant_id}': "
            f"already registered by '{prior_source}' with different payload."
        )
        conflict_ev = SourceEvent(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            idempotency_key=payload.idempotency_key,
            source_domain="workforce",
            event_type=f"WF_{payload.event_type.upper()}",
            asset_id=prior_ev.asset_id,
            line_id=prior_ev.line_id,
            employee_id=prior_ev.employee_id,
            root_event_id=prior_ev.root_event_id,
            parent_event_id=prior_ev.id,
            hop_count=0,
            occurred_at_utc=event_ts,
            quality_status="conflict",
            dedupe_status="conflict_rejected",
            dedupe_of_event_id=prior_ev.id,
            case_id=prior_ev.case_id,
            payload={
                "event_type": payload.event_type,
                "source_system": req_source,
                "payload_hash": req_hash,
                "prior_source_system": prior_source,
                "prior_payload_hash": prior_hash,
                "event_ts_utc": event_ts.isoformat(),
                "outcome": "conflict",
            },
            config_version=plant.config_version,
            is_synthetic=prior_ev.is_synthetic,
        )
        db.add(conflict_ev)
        aud = log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="workforce_event_conflict",
            case_id=prior_ev.case_id,
            message=conflict_msg,
            details={
                "idempotency_key": payload.idempotency_key,
                "existing_event_id": prior_ev.id,
                "existing_source_system": prior_source,
                "incoming_source_system": req_source,
            },
            at_utc=event_ts,
        )
        db.flush()
        audit_id = aud.id
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            source_event_id=conflict_ev.id,
            case_id=prior_ev.case_id,
            decision_mode="deterministic",
            model_used=False,
            failure_category="idempotency_payload_conflict",
            retry_or_fallback_outcome="rejected_conflict_with_audit",
            summary=conflict_msg,
        )
        db.commit()
        return {
            "outcome": "conflict",
            "status": "conflict",
            "detail": conflict_msg,
            "existing_event_id": prior_ev.id,
            "existing_source_system": prior_source,
            "audit_event_id": audit_id,
            "event_type": payload.event_type,
            "source_system": req_source,
            "event_ts_utc": event_ts.isoformat(),
            "case_id": None,
            "case_code": None,
            "threshold_crossed": False,
            "advisory_only": True,
            "external_writes": False,
        }

    # 2. Validate plant-scoped entity and serialize on target entity lock
    emp: Employee | None = None
    vendor: Vendor | None = None
    affected_shifts: list[str] = []
    affected_lines: list[str] = []

    if payload.event_type in {"absence", "separation", "return_from_absence"}:
        _acquire_xact_lock(db, "wf_target_entity", f"{plant_id}:employee:{payload.employee_id}")
        emp = db.get(Employee, payload.employee_id)
        if not emp or emp.plant_id != plant_id:
            raise ValueError(f"Employee '{payload.employee_id}' not found in plant '{plant_id}'.")
        if not plant.is_synthetic and emp.is_synthetic:
            raise ValueError(f"Employee '{payload.employee_id}' is synthetic and cannot be used for live-plant events.")
        affected_shifts = [emp.shift_id] if emp.shift_id else []
        affected_lines = [emp.line_id] if emp.line_id else []

        # Compute latest recorded event timestamp on this employee (SourceEvent, Absence, Attrition)
        latest_candidates = [
            db.scalar(
                select(func.max(SourceEvent.occurred_at_utc)).where(
                    SourceEvent.plant_id == plant_id,
                    SourceEvent.source_domain == "workforce",
                    SourceEvent.employee_id == emp.id,
                    SourceEvent.dedupe_status == "accepted",
                )
            ),
            db.scalar(
                select(func.max(WorkforceAbsenceRecord.absence_date_utc)).where(
                    WorkforceAbsenceRecord.plant_id == plant_id,
                    WorkforceAbsenceRecord.employee_id == emp.id,
                )
            ),
            db.scalar(
                select(func.max(WorkforceAttritionRecord.separation_date_utc)).where(
                    WorkforceAttritionRecord.plant_id == plant_id,
                    WorkforceAttritionRecord.employee_id == emp.id,
                )
            ),
        ]
        latest_ts = max((ensure_utc(t) for t in latest_candidates if t is not None), default=None)
    else:
        _acquire_xact_lock(db, "wf_target_entity", f"{plant_id}:vendor:{payload.vendor_id}")
        vendor = db.get(Vendor, payload.vendor_id)
        if not vendor or vendor.plant_id != plant_id:
            raise ValueError(f"Vendor '{payload.vendor_id}' not found in plant '{plant_id}'.")
        if not plant.is_synthetic and vendor.is_synthetic:
            raise ValueError(f"Vendor '{payload.vendor_id}' is synthetic and cannot be used for live-plant events.")
        if payload.event_type == "vendor_recovery" and payload.new_contract_headcount_cap is not None and payload.new_contract_headcount_cap < vendor.contract_headcount_cap:
            raise ValueError(
                f"vendor_recovery cap ({payload.new_contract_headcount_cap}) cannot be less than current cap ({vendor.contract_headcount_cap}); use vendor_capacity_change."
            )
        latest_vnd = db.scalar(
            select(func.max(SourceEvent.occurred_at_utc)).where(
                SourceEvent.plant_id == plant_id,
                SourceEvent.source_domain == "workforce",
                SourceEvent.event_type.in_(["WF_VENDOR_CAPACITY_CHANGE", "WF_VENDOR_RECOVERY"]),
                SourceEvent.dedupe_status == "accepted",
                SourceEvent.payload["vendor_id"].as_string() == vendor.id,
            )
        )
        latest_ts = ensure_utc(latest_vnd) if latest_vnd is not None else None

    # 3. Late/stale event: recovery events require strictly newer timestamps; disruption events reject older timestamps
    is_stale = latest_ts is not None and (event_ts <= latest_ts if is_recovery else event_ts < latest_ts)
    if is_stale and latest_ts is not None:
        stale_reason = (
            f"Event timestamp {event_ts.isoformat()} is older than newer recorded state at {latest_ts.isoformat()}; "
            "preserved as history without overwriting current operational state."
            if event_ts < latest_ts
            else f"Recovery event timestamp {event_ts.isoformat()} is not strictly newer than latest accepted event at {latest_ts.isoformat()}; operational state left unchanged."
        )
        if payload.event_type == "absence" and emp is not None:
            lower_r = payload.reason.lower()
            abs_cat = payload.category or (
                "annual_leave"
                if payload.planned
                else "sick_leave"
                if "sick" in lower_r
                else "emergency_leave"
                if "emerg" in lower_r
                else "no_show"
            )
            db.add(
                WorkforceAbsenceRecord(
                    id=str(uuid.uuid4()),
                    plant_id=plant_id,
                    employee_id=emp.id,
                    vendor_id=emp.vendor_id,
                    shift_id=emp.shift_id,
                    line_id=emp.line_id,
                    employment_type=emp.employment_type or "direct",
                    absence_date_utc=event_ts,
                    category=abs_cat,
                    planned=payload.planned,
                    reason=payload.reason,
                    source_system=req_source,
                    idempotency_key=payload.idempotency_key,
                    is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch,
                )
            )
        elif payload.event_type == "separation" and emp is not None:
            v_obj = db.get(Vendor, emp.vendor_id) if emp.vendor_id else None
            sep_cat = payload.category or ("contract_end" if emp.employment_type == "contractor" else "voluntary_resignation")
            db.add(
                WorkforceAttritionRecord(
                    id=str(uuid.uuid4()),
                    plant_id=plant_id,
                    employee_id=emp.id,
                    employee_name=emp.name,
                    role=emp.role,
                    department=emp.department,
                    line_id=emp.line_id,
                    shift_id=emp.shift_id,
                    employment_type=emp.employment_type or "direct",
                    vendor_id=emp.vendor_id,
                    vendor_name=v_obj.name if v_obj else None,
                    separation_date_utc=event_ts,
                    category=sep_cat,
                    voluntary=payload.voluntary,
                    notes=payload.reason,
                    source_system=req_source,
                    idempotency_key=payload.idempotency_key,
                    is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch,
                )
            )
        stale_resp: dict[str, Any] = {
            "outcome": "stale",
            "status": "stale",
            "event_type": payload.event_type,
            "source_system": req_source,
            "event_ts_utc": event_ts.isoformat(),
            "latest_recorded_event_ts_utc": latest_ts.isoformat(),
            "preserved_as_history": True,
            "detail": stale_reason,
            "threshold_crossed": False,
            "case_id": None,
            "case_code": None,
            "recommendations": [],
            "advisory_only": True,
            "external_writes": False,
        }
        stale_ev = SourceEvent(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            idempotency_key=payload.idempotency_key,
            source_domain="workforce",
            event_type=f"WF_{payload.event_type.upper()}",
            asset_id=None,
            line_id=emp.line_id if emp else None,
            zone_id=None,
            employee_id=emp.id if emp else None,
            hop_count=0,
            occurred_at_utc=event_ts,
            quality_status="stale",
            dedupe_status="stale_rejected",
            claims_idempotency_key=True,
            payload={
                "event_type": payload.event_type,
                "employee_id": payload.employee_id,
                "vendor_id": payload.vendor_id,
                "source_system": req_source,
                "payload_hash": req_hash,
                "event_ts_utc": event_ts.isoformat(),
                "reason": payload.reason.strip(),
                "outcome": "stale",
                "original_response": stale_resp,
            },
            config_version=plant.config_version,
            source_id=payload.source_id or req_source,
            source_sequence=payload.source_sequence,
            schema_version=payload.schema_version,
            payload_hash=req_hash,
            received_at_utc=utcnow(),
            is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch,
        )
        stale_ev.root_event_id = stale_ev.id
        db.add(stale_ev)
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="workforce_event_stale",
            message=stale_reason,
            details={"idempotency_key": payload.idempotency_key, "source_system": req_source, "event_type": payload.event_type},
            at_utc=event_ts,
        )
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            source_event_id=stale_ev.id,
            decision_mode="deterministic",
            model_used=False,
            failure_category="stale_out_of_order_event",
            retry_or_fallback_outcome="preserved_as_history_no_overwrite",
            summary=stale_reason,
        )
        db.commit()
        return stale_resp

    # Reject non-stale event for an already-separated employee as a state conflict (never silently reactivate/overwrite)
    if emp is not None and not emp.is_active:
        conflict_msg = (
            f"Conflict for key '{payload.idempotency_key}': employee '{emp.id}' is already separated/inactive; "
            "incoming event requires an explicit customer HRMS reconciliation policy."
        )
        sep_conflict_ev = SourceEvent(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            idempotency_key=payload.idempotency_key,
            source_domain="workforce",
            event_type=f"WF_{payload.event_type.upper()}",
            line_id=emp.line_id,
            employee_id=emp.id,
            hop_count=0,
            occurred_at_utc=event_ts,
            quality_status="conflict",
            dedupe_status="conflict_rejected",
            payload={
                "event_type": payload.event_type,
                "employee_id": emp.id,
                "source_system": req_source,
                "payload_hash": req_hash,
                "event_ts_utc": event_ts.isoformat(),
                "outcome": "conflict",
            },
            config_version=plant.config_version,
            source_id=payload.source_id or req_source,
            source_sequence=payload.source_sequence,
            schema_version=payload.schema_version,
            payload_hash=req_hash,
            received_at_utc=utcnow(),
            is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch,
        )
        db.add(sep_conflict_ev)
        aud = log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="workforce_event_conflict",
            message=conflict_msg,
            details={"employee_id": emp.id, "idempotency_key": payload.idempotency_key},
            at_utc=event_ts,
        )
        db.flush()
        audit_id = aud.id
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            source_event_id=sep_conflict_ev.id,
            decision_mode="deterministic",
            model_used=False,
            failure_category="separated_employee_state_conflict",
            retry_or_fallback_outcome="rejected_conflict_with_audit",
            summary=conflict_msg,
        )
        db.commit()
        return {
            "outcome": "conflict",
            "status": "conflict",
            "detail": conflict_msg,
            "audit_event_id": audit_id,
            "event_type": payload.event_type,
            "source_system": req_source,
            "event_ts_utc": event_ts.isoformat(),
            "case_id": None,
            "case_code": None,
            "threshold_crossed": False,
            "advisory_only": True,
            "external_writes": False,
        }

    if payload.source_sequence is not None:
        latest_stream_event = db.scalar(
            select(SourceEvent)
            .where(
                SourceEvent.plant_id == plant_id,
                SourceEvent.source_domain == "workforce",
                SourceEvent.source_id == source_id,
                SourceEvent.dedupe_status == "accepted",
                SourceEvent.source_sequence.is_not(None),
            )
            .order_by(desc(SourceEvent.source_sequence), desc(SourceEvent.received_at_utc))
            .limit(1)
        )
        sequence_status = None
        latest_seq = latest_stream_event.source_sequence if latest_stream_event else None
        if latest_stream_event and latest_seq is not None and payload.source_sequence == latest_seq:
            sequence_status = "suppressed_duplicate" if req_hash == latest_stream_event.payload_hash else "sequence_conflict"
        elif latest_stream_event and latest_seq is not None and payload.source_sequence < latest_seq:
            sequence_status = "stale_sequence"
        if sequence_status and latest_stream_event is not None:
            sequence_reason = (
                "Source sequence replayed with the same payload."
                if sequence_status == "suppressed_duplicate"
                else "Source sequence was reused with a different payload."
                if sequence_status == "sequence_conflict"
                else f"Source sequence {payload.source_sequence} is older than accepted sequence {latest_seq}."
            )
            rejected_ev = SourceEvent(
                id=str(uuid.uuid4()),
                plant_id=plant_id,
                idempotency_key=payload.idempotency_key,
                source_domain="workforce",
                event_type=f"WF_{payload.event_type.upper()}",
                asset_id=latest_stream_event.asset_id if latest_stream_event else None,
                line_id=latest_stream_event.line_id if latest_stream_event else None,
                employee_id=payload.employee_id,
                source_id=source_id,
                source_sequence=payload.source_sequence,
                schema_version=payload.schema_version,
                payload_hash=req_hash,
                received_at_utc=utcnow(),
                root_event_id=latest_stream_event.root_event_id if latest_stream_event else None,
                parent_event_id=latest_stream_event.id if latest_stream_event else None,
                hop_count=0,
                occurred_at_utc=event_ts,
                quality_status="rejected",
                dedupe_status=sequence_status,
                dedupe_of_event_id=latest_stream_event.id if sequence_status == "suppressed_duplicate" and latest_stream_event else None,
                case_id=latest_stream_event.case_id if latest_stream_event else None,
                payload={"source_system": req_source, "payload_hash": req_hash, "rejection_reason": sequence_reason},
                config_version=plant.config_version,
                is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch,
            )
            db.add(rejected_ev)
            log_audit(
                db,
                plant_id=plant_id,
                actor_role=actor.role,
                actor_name=actor.actor_name,
                kind="source_sequence_rejected",
                case_id=rejected_ev.case_id,
                message=f"Workforce source '{source_id}' sequence {payload.source_sequence} was quarantined: {sequence_reason}",
                details={"source_id": source_id, "source_sequence": payload.source_sequence, "status": sequence_status},
                at_utc=event_ts,
            )
            record_agent_run(
                db,
                plant_id=plant_id,
                agent_name="WorkforceAgent",
                trigger_kind="workforce_change_event",
                started_at_utc=started_utc,
                ended_at_utc=utcnow(),
                status="partial",
                source_event_id=rejected_ev.id,
                decision_mode="deterministic",
                model_used=False,
                failure_category="stale_source_sequence" if sequence_status == "stale_sequence" else "source_sequence_conflict",
                retry_or_fallback_outcome="quarantined_without_state_mutation",
                summary=sequence_reason,
            )
            db.commit()
            return {
                "outcome": "rejected_sequence",
                "status": sequence_status,
                "source_id": source_id,
                "source_sequence": payload.source_sequence,
                "latest_sequence": latest_stream_event.source_sequence if latest_stream_event else None,
                "detail": sequence_reason,
                "case_id": rejected_ev.case_id,
                "advisory_only": True,
                "external_writes": False,
            }

    # 4. Serialize plant coverage recalculation & case creation/correlation atomically
    _acquire_xact_lock(db, "wf_coverage_eval", plant_id)

    abs_rec: WorkforceAbsenceRecord | None = None
    vendor_impact: dict[str, Any] | None = None
    src_payload: dict[str, Any] = {
        "event_type": payload.event_type,
        "employee_id": payload.employee_id,
        "vendor_id": payload.vendor_id,
        "source_system": req_source,
        "payload_hash": req_hash,
        "event_ts_utc": event_ts.isoformat(),
        "source_id": payload.source_id or req_source,
        "source_sequence": payload.source_sequence,
        "schema_version": payload.schema_version,
        "reason": payload.reason.strip(),
    }
    src_ev = SourceEvent(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        idempotency_key=payload.idempotency_key,
        source_domain="workforce",
        event_type=f"WF_{payload.event_type.upper()}",
        asset_id=None,
        line_id=emp.line_id if emp else None,
        zone_id=None,
        employee_id=emp.id if emp else None,
        source_id=payload.source_id or req_source,
        source_sequence=payload.source_sequence,
        schema_version=payload.schema_version,
        payload_hash=req_hash,
        received_at_utc=utcnow(),
        hop_count=0,
        occurred_at_utc=event_ts,
        quality_status="good",
        dedupe_status="accepted",
        claims_idempotency_key=True,
        payload=src_payload,
        config_version=plant.config_version,
        is_synthetic=plant.is_synthetic and actor.is_synthetic_role_switch,
    )
    src_ev.root_event_id = src_ev.id
    db.add(src_ev)
    db.flush()

    if payload.event_type == "absence" and emp is not None:
        if payload.planned:
            emp.on_leave = True
        else:
            emp.absent = True
        lower_r = payload.reason.lower()
        abs_cat = payload.category or (
            "annual_leave"
            if payload.planned
            else "sick_leave"
            if "sick" in lower_r
            else "emergency_leave"
            if "emerg" in lower_r
            else "no_show"
        )
        abs_rec = WorkforceAbsenceRecord(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            employee_id=emp.id,
            vendor_id=emp.vendor_id,
            shift_id=emp.shift_id,
            line_id=emp.line_id,
            employment_type=emp.employment_type or "direct",
            absence_date_utc=event_ts,
            category=abs_cat,
            planned=payload.planned,
            reason=payload.reason.strip(),
            source_system=req_source,
            idempotency_key=payload.idempotency_key,
            is_synthetic=src_ev.is_synthetic,
        )
        db.add(abs_rec)
        db.flush()
    elif payload.event_type == "separation" and emp is not None:
        v_obj = db.get(Vendor, emp.vendor_id) if emp.vendor_id else None
        sep_cat = payload.category or ("contract_end" if emp.employment_type == "contractor" else "voluntary_resignation")
        db.add(
            WorkforceAttritionRecord(
                id=str(uuid.uuid4()),
                plant_id=plant_id,
                employee_id=emp.id,
                employee_name=emp.name,
                role=emp.role,
                department=emp.department,
                line_id=emp.line_id,
                shift_id=emp.shift_id,
                employment_type=emp.employment_type or "direct",
                vendor_id=emp.vendor_id,
                vendor_name=v_obj.name if v_obj else None,
                separation_date_utc=event_ts,
                category=sep_cat,
                voluntary=payload.voluntary,
                notes=payload.reason.strip(),
                source_system=req_source,
                idempotency_key=payload.idempotency_key,
                is_synthetic=src_ev.is_synthetic,
            )
        )
        emp.is_active = False
        emp.assigned_case_id = None
        db.flush()
    elif payload.event_type == "vendor_capacity_change" and vendor is not None:
        if payload.new_contract_headcount_cap is not None:
            vendor.contract_headcount_cap = payload.new_contract_headcount_cap
        if payload.new_active_status is not None:
            vendor.active = payload.new_active_status
        db.flush()
        vendor_impact = assess_vendor_capacity_impact(db, plant_id=plant_id, vendor=vendor)
        coverage = vendor_impact["affected_coverage"]
        affected_shifts = coverage["affected_shift_ids"]
        affected_lines = coverage["affected_line_ids"]
    elif payload.event_type == "return_from_absence" and emp is not None:
        emp.absent = False
        emp.on_leave = False
        db.flush()
        coverage = recalculate_affected_coverage(
            db,
            plant_id=plant_id,
            shift_ids=affected_shifts,
            line_ids=affected_lines,
        )
    elif payload.event_type == "vendor_recovery" and vendor is not None:
        if payload.new_contract_headcount_cap is not None:
            vendor.contract_headcount_cap = payload.new_contract_headcount_cap
        if payload.new_active_status is not None:
            vendor.active = payload.new_active_status
        elif not vendor.active:
            vendor.active = True
        db.flush()
        vendor_impact = assess_vendor_capacity_impact(db, plant_id=plant_id, vendor=vendor)
        coverage = vendor_impact["affected_coverage"]
        affected_shifts = coverage["affected_shift_ids"]
        affected_lines = coverage["affected_line_ids"]

    # Explicit recovery workflow branch: reassess open workforce cases without creating duplicates or closing cases directly
    if is_recovery:
        if payload.event_type == "return_from_absence" and emp is not None:
            if affected_lines:
                slot_ok = not bool(coverage["threshold_crossed"])
            else:
                dept_avail = int(
                    db.scalar(
                        select(func.count(Employee.id)).where(
                            Employee.plant_id == plant_id,
                            Employee.is_active.is_(True),
                            Employee.shift_id == emp.shift_id,
                            Employee.department == emp.department,
                            Employee.absent.is_(False),
                            Employee.on_leave.is_(False),
                            Employee.weekly_off.is_(False),
                        )
                    )
                    or 0
                )
                slot_ok = dept_avail >= 2
        else:
            slot_ok = not bool(vendor_impact and vendor_impact["threshold_crossed"])

        # Identify related open workforce cases in this plant without opening new cases
        open_wf_cases = db.scalars(
            select(IncidentCase)
            .where(
                IncidentCase.plant_id == plant_id,
                IncidentCase.status != "Closed",
            )
            .order_by(desc(IncidentCase.opened_at_utc))
        ).all()

        related_cases: list[IncidentCase] = []
        target_line_set = set(affected_lines)
        for c in open_wf_cases:
            domains = set(c.domains_involved or [])
            if c.primary_domain != "workforce" and "workforce" not in domains:
                continue
            line_overlap = bool(target_line_set & set(c.affected_lines or []))
            linked_emp = bool(
                emp is not None
                and db.scalar(
                    select(SourceEvent.id).where(
                        SourceEvent.case_id == c.id,
                        SourceEvent.employee_id == emp.id,
                    )
                )
            )
            linked_vnd = bool(
                vendor is not None
                and db.scalar(
                    select(SourceEvent.id).where(
                        SourceEvent.case_id == c.id,
                        SourceEvent.payload["vendor_id"].as_string() == vendor.id,
                    )
                )
            )
            if line_overlap or linked_emp or linked_vnd:
                related_cases.append(c)

        reassessed_cases: list[dict[str, Any]] = []
        rec_ev_codes: list[str] = []
        all_cases_resolved = True

        for rel_case in related_cases:
            case_lines = list(rel_case.affected_lines or []) or affected_lines
            case_cov = recalculate_affected_coverage(
                db,
                plant_id=plant_id,
                shift_ids=affected_shifts or [current_shift_for_time(db, event_ts, plant_id=plant_id)],
                line_ids=case_lines,
            )
            case_shift = (affected_shifts or [current_shift_for_time(db, event_ts, plant_id=plant_id)])[0]
            case_line = case_lines[0] if case_lines else None
            eff_skill = (
                _infer_workforce_skill_for_employee(db, emp, plant_id)
                if emp is not None
                else ("Press Operation" if plant_id == "PL-02" else "CNC Operation")
            )
            case_risk = assess_workforce_staffing_risk(
                db,
                plant_id=plant_id,
                now_utc=event_ts,
                shift_id=case_shift,
                line_id=case_line,
                required_skill=eff_skill,
                case_id=rel_case.id,
            )

            if case_lines:
                case_met = not bool(case_cov["threshold_crossed"])
            else:
                case_met = slot_ok
            if vendor_impact and vendor_impact["threshold_crossed"]:
                case_met = False
            if not case_met:
                all_cases_resolved = False

            ev = create_evidence(
                db,
                case_id=rel_case.id,
                evidence_type="ROSTER",
                source=req_source,
                description=(
                    f"{payload.event_type} ({payload.idempotency_key}) reassessed staffing coverage: "
                    f"gap={case_cov['total_gap']}, resolved={case_met}, verification_required=True."
                ),
                payload={"affected_coverage": case_cov, "vendor_impact": vendor_impact, "risk_resolved": case_met},
                at_utc=event_ts,
            )
            rec_ev_codes.append(ev.evidence_code)

            # Update findings & recommendations cleanly WITHOUT creating duplicate actions or approvals
            db.add(
                AgentFinding(
                    id=str(uuid.uuid4()),
                    case_id=rel_case.id,
                    domain="workforce",
                    finding_type="WORKFORCE_RECOVERY_REASSESSED",
                    title=f"Workforce recovery reassessment — {rel_case.case_code}",
                    summary=(
                        "Staffing threshold now met; ready for recovery verification before case closure."
                        if case_met
                        else f"Staffing coverage improved/updated, but threshold remains unmet (gap={case_cov['total_gap']})."
                    ),
                    severity="Low" if case_met else "Medium",
                    confidence=derive_confidence(
                        [{"measured": bool(ev.evidence_code), "quality": "good"}],
                        is_synthetic=False,
                    )[0],
                    evidence_ids=[ev.evidence_code],
                    metrics={
                        "event_type": payload.event_type,
                        "source_system": req_source,
                        "affected_total_gap": case_cov["total_gap"],
                        "staffing_risk_level": case_risk["risk_level"],
                        "staffing_risk_score": case_risk["risk_score"],
                        "coverage_met": case_met,
                        "confidence_basis": derive_confidence(
                            [{"measured": bool(ev.evidence_code), "quality": "good"}],
                            is_synthetic=False,
                        )[1],
                    },
                    is_deterministic=True,
                    created_at_utc=event_ts,
                )
            )

            existing_recs = list(rel_case.recommendations or [])
            updated_recs: list[dict[str, Any]] = []
            if existing_recs:
                for rec in existing_recs:
                    r_copy = dict(rec)
                    ev_ids = list(r_copy.get("evidence_ids") or [])
                    if ev.evidence_code not in ev_ids:
                        ev_ids.append(ev.evidence_code)
                    r_copy["evidence_ids"] = ev_ids
                    if case_met:
                        r_copy["reason"] = (
                            f"Staffing coverage restored on {case_line or case_shift} after {payload.event_type} "
                            f"(gap={case_cov['total_gap']}). Proceed to Recovery Verification; restricted actions remain approval-gated."
                        )
                        r_copy["expected_benefit"] = "Confirms operational staffing recovery via verification without auto-executing restricted cover."
                    else:
                        r_copy["reason"] = (
                            f"Partial recovery via {payload.event_type}: gap={case_cov['total_gap']} remains on "
                            f"{case_line or case_shift}; existing restricted recommendation remains valid."
                        )
                    r_copy["approval_required"] = True
                    r_copy["allowed_auto_action"] = False
                    updated_recs.append(r_copy)
                rel_case.recommendations = _validate_recommendations(updated_recs)

            if rel_case.status == "Detected" or (case_met and rel_case.status in {"Acknowledged", "In Execution"}):
                next_status = "Pending Verification" if case_met else None
            else:
                next_status = None

            append_case_event(
                db,
                rel_case,
                event_kind="workforce_recovery_reassessed",
                to_status=next_status,
                actor_role="Workforce Agent",
                actor_name=req_source,
                summary=(
                    f"{payload.event_type} from '{req_source}' restored required coverage on {case_line or case_shift} "
                    "(awaiting formal recovery verification before closure)."
                    if case_met
                    else f"{payload.event_type} from '{req_source}' updated coverage (gap={case_cov['total_gap']} remains; approval requirements preserved)."
                ),
                details={"evidence_used": [ev.evidence_code], "affected_coverage": case_cov, "coverage_met": case_met},
                at_utc=event_ts,
            )
            reassessed_cases.append(
                {
                    "case_id": rel_case.id,
                    "case_code": rel_case.case_code,
                    "status": rel_case.status,
                    "coverage_met": case_met,
                    "affected_coverage": case_cov,
                }
            )

        if related_cases:
            src_ev.case_id = related_cases[0].id

        overall_resolved = bool(slot_ok and all_cases_resolved)
        outcome_name = "applied_recovery" if overall_resolved else "recorded_without_resolving_risk"
        res_rec = {
            "outcome": outcome_name,
            "status": outcome_name,
            "event_type": payload.event_type,
            "source_system": req_source,
            "event_ts_utc": event_ts.isoformat(),
            "risk_resolved": overall_resolved,
            "threshold_crossed": not overall_resolved,
            "case_closed": False,
            "verification_required": bool(related_cases),
            "case_id": related_cases[0].id if related_cases else None,
            "case_code": related_cases[0].case_code if related_cases else None,
            "reassessed_cases": reassessed_cases,
            "affected_coverage": coverage,
            "vendor_impact": vendor_impact,
            "recommendations": related_cases[0].recommendations if related_cases else [],
            "advisory_only": True,
            "external_writes": False,
        }
        src_ev.payload = {**src_payload, "outcome": outcome_name, "original_response": res_rec}
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind=f"workforce_{outcome_name}",
            case_id=related_cases[0].id if related_cases else None,
            message=(
                f"Processed {payload.event_type} from '{req_source}' at {event_ts.isoformat()} -> {outcome_name} "
                f"(reassessed {len(reassessed_cases)} open case(s); zero auto-approvals, zero VMS/HRMS writes)."
            ),
            details={"affected_coverage": coverage, "vendor_impact": vendor_impact, "reassessed_cases": reassessed_cases},
            at_utc=event_ts,
        )
        for rel_case in related_cases:
            recalculate_case_impact_ledger(db, case=rel_case, now_utc=event_ts)
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="succeeded" if overall_resolved else "partial",
            source_event_id=src_ev.id,
            case_id=related_cases[0].id if related_cases else None,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=rec_ev_codes,
            recommendation_ids=[r["id"] for r in (related_cases[0].recommendations or []) if r.get("id")] if related_cases else [],
            permitted_tools_used=["record_evidence"] if rec_ev_codes else [],
            failure_category=None if overall_resolved else "workforce_risk_unresolved",
            retry_or_fallback_outcome="awaiting_recovery_verification" if overall_resolved else "partial_recovery_risk_remains",
            summary=f"Processed {payload.event_type} -> {outcome_name}; reassessed {len(reassessed_cases)} case(s).",
        )
        if related_cases:
            live_bus.emit_durable(
                db,
                event_type="case_updated",
                data={
                    "plant_id": plant_id,
                    "case_id": related_cases[0].id,
                    "case_code": related_cases[0].case_code,
                    "outcome": outcome_name,
                },
                plant_id=plant_id,
                case_id=related_cases[0].id,
                source_event_id=src_ev.id,
            )
        db.commit()
        return res_rec

    if payload.event_type in {"absence", "separation"} and emp is not None:
        coverage = recalculate_affected_coverage(
            db,
            plant_id=plant_id,
            shift_ids=affected_shifts,
            line_ids=affected_lines,
        )
        if affected_lines:
            threshold_crossed = bool(coverage["threshold_crossed"])
        else:
            dept_avail = int(
                db.scalar(
                    select(func.count(Employee.id)).where(
                        Employee.plant_id == plant_id,
                        Employee.is_active.is_(True),
                        Employee.shift_id == emp.shift_id,
                        Employee.department == emp.department,
                        Employee.absent.is_(False),
                        Employee.on_leave.is_(False),
                        Employee.weekly_off.is_(False),
                    )
                )
                or 0
            )
            threshold_crossed = dept_avail < 2
    else:
        threshold_crossed = bool(vendor_impact and vendor_impact["threshold_crossed"])

    if not threshold_crossed:
        res_no_risk = {
            "outcome": "recorded_without_actionable_risk",
            "status": "recorded_without_actionable_risk",
            "event_type": payload.event_type,
            "source_system": req_source,
            "event_ts_utc": event_ts.isoformat(),
            "threshold_crossed": False,
            "case_id": None,
            "case_code": None,
            "affected_coverage": coverage,
            "vendor_impact": vendor_impact,
            "recommendations": [],
            "advisory_only": True,
            "external_writes": False,
        }
        src_ev.payload = {**src_payload, "outcome": "recorded_without_actionable_risk", "original_response": res_no_risk}
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="workforce_event_no_risk",
            message=(
                f"Recorded {payload.event_type} from '{req_source}' at {event_ts.isoformat()} "
                "without opening a case (no staffing threshold crossed; advisory only, zero HRMS/VMS writes)."
            ),
            details={"affected_coverage": coverage, "vendor_impact": vendor_impact},
            at_utc=event_ts,
        )
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            source_event_id=src_ev.id,
            decision_mode="deterministic",
            model_used=False,
            summary=f"Recorded {payload.event_type} without opening case (staffing threshold not crossed).",
        )
        db.commit()
        return res_no_risk

    primary_shift = affected_shifts[0] if affected_shifts else current_shift_for_time(db, event_ts, plant_id=plant_id)
    primary_line = affected_lines[0] if affected_lines else None
    eff_skill = (
        _infer_workforce_skill_for_employee(db, emp, plant_id)
        if emp is not None
        else (
            ("Press Operation" if plant_id == "PL-02" else "CNC Operation")
            if plant.is_synthetic
            else canonical_skill_code(vendor.specialty or "") if vendor is not None else ""
        )
    )
    if not eff_skill:
        raise MissingPlantConfiguration(plant_id, "workforce_vendor_coverage_skill")
    need_loto = plant.is_synthetic and eff_skill in {"Compressor Maintenance", "Electrical", "Electrical Diagnostics", "LOTO"}
    eligible, excluded = evaluate_workforce_candidates(
        db,
        required_skill=eff_skill,
        target_shift=primary_shift,
        target_line_id=primary_line,
        need_loto=need_loto,
        persist=False,
        plant_id=plant_id,
    )
    chosen = eligible[0] if eligible else None
    staffing_risk = assess_workforce_staffing_risk(
        db,
        plant_id=plant_id,
        now_utc=event_ts,
        shift_id=primary_shift,
        line_id=primary_line,
        required_skill=eff_skill,
    )
    vendor_opt = next(
        (o for o in staffing_risk.get("recommended_options", []) if o.get("option_type") == "vendor_standby_dispatch"),
        None,
    )

    correlation_zones = set(db.scalars(
        select(ProductionLine.zone_id).where(
            ProductionLine.plant_id == plant_id,
            ProductionLine.id.in_(affected_lines),
        )
    ).all()) if affected_lines else set()
    correlation_zone_id = next(iter(correlation_zones)) if len(correlation_zones) == 1 else None
    src_ev.zone_id = correlation_zone_id

    existing_case, corr_reason = _find_correlatable_case(
        db,
        plant_id=plant_id,
        asset_id=None,
        line_ids=affected_lines,
        now_utc=event_ts,
        corr_window_s=corr_s,
        is_synthetic=src_ev.is_synthetic,
        source_domain="workforce",
        zone_id=correlation_zone_id,
    )
    if existing_case:
        _link_case_source_event(existing_case, src_ev)
        if abs_rec is not None:
            abs_rec.case_id = existing_case.id
        if "workforce" not in (existing_case.domains_involved or []):
            existing_case.domains_involved = (existing_case.domains_involved or []) + ["workforce"]
        if emp is not None:
            evaluate_workforce_candidates(
                db,
                required_skill=eff_skill,
                target_shift=primary_shift,
                target_line_id=primary_line,
                need_loto=need_loto,
                case_id=existing_case.id,
                request_type=f"WF_{payload.event_type.upper()}",
                persist=True,
                plant_id=plant_id,
            )
        ev = create_evidence(
            db,
            case_id=existing_case.id,
            evidence_type="ROSTER",
            source=req_source,
            description=(
                f"{payload.event_type} event ({payload.idempotency_key}) recalculated affected coverage "
                f"(gap={coverage['total_gap']}, risk={staffing_risk['risk_level']})."
            ),
            payload={"affected_coverage": coverage, "vendor_impact": vendor_impact},
            at_utc=event_ts,
        )
        append_case_event(
            db,
            existing_case,
            event_kind="correlated",
            to_status=None,
            actor_role="Workforce Agent",
            actor_name="Correlation Bus",
            summary=f"Correlated {payload.event_type} from '{req_source}' into {existing_case.case_code}: {corr_reason}",
            details={"evidence_used": [ev.evidence_code], "affected_coverage": coverage},
            at_utc=event_ts,
        )
        res_corr = {
            "outcome": "applied",
            "status": "applied",
            "case_action": "correlated",
            "event_type": payload.event_type,
            "source_system": req_source,
            "event_ts_utc": event_ts.isoformat(),
            "threshold_crossed": True,
            "case_id": existing_case.id,
            "case_code": existing_case.case_code,
            "affected_coverage": coverage,
            "vendor_impact": vendor_impact,
            "staffing_risk": staffing_risk,
            "recommendations": existing_case.recommendations or [],
            "advisory_only": True,
            "external_writes": False,
        }
        src_ev.payload = {**src_payload, "outcome": "applied", "original_response": res_corr}
        recalculate_case_impact_ledger(db, case=existing_case, now_utc=event_ts)
        if (existing_case.business_impact or {}).get("recovery_option_plan"):
            _rank_and_persist_case_recovery_plan(db, case=existing_case, now_utc=event_ts, source_event_id=src_ev.id)
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="WorkforceAgent",
            trigger_kind="workforce_change_event",
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            source_event_id=src_ev.id,
            case_id=existing_case.id,
            decision_mode="deterministic",
            model_used=False,
            evidence_ids=[ev.evidence_code],
            recommendation_ids=[r["id"] for r in (existing_case.recommendations or []) if r.get("id")],
            permitted_tools_used=["open_or_correlate_case", "record_evidence"],
            summary=f"Correlated {payload.event_type} into {existing_case.case_code} ({corr_reason}).",
        )
        live_bus.emit_durable(
            db,
            event_type="case_updated",
            data={"plant_id": plant_id, "case_id": existing_case.id, "case_code": existing_case.case_code},
            plant_id=plant_id,
            case_id=existing_case.id,
            source_event_id=src_ev.id,
        )
        db.commit()
        return res_corr

    case_id = str(uuid.uuid4())
    case_code = _next_case_code(db)
    owner_role = "Workforce Coordinator"
    owner_name = _owner_name_for_role(db, owner_role, plant_id)
    deadline = event_ts + timedelta(seconds=exec_sla_s)
    line_obj = db.get(ProductionLine, primary_line) if primary_line else None

    shortfall = max(1, int(coverage.get("max_shortfall") or 0))
    est_cost = (
        chosen.est_ot_cost
        if chosen
        else (round(8.0 * plant.overtime_hourly_rate * shortfall, 0) if plant.is_synthetic else None)
    )
    out_loss_uph = round((line_obj.rated_uph * 0.25) if line_obj else 0.0, 1)
    severity = "High" if (shortfall >= 2 or staffing_risk["risk_level"] == "high" or (vendor_impact and vendor_impact["deactivated_with_crew"])) else "Medium"

    cost_description = f"estimated staffing cost {sym}{est_cost:,.0f}" if est_cost is not None else "staffing cost unavailable"

    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=False,
        severity=severity,
        stopped_lines_count=0,
        output_loss_uph=out_loss_uph,
        max_urgency_weight=1.35 if line_obj else 1.1,
        est_downtime_min=20 * shortfall,
        est_cost_exposure=est_cost,
        confidence=derive_confidence(
            [{"measured": bool(chosen), "quality": "good" if chosen else "unknown"}],
            is_synthetic=plant.is_synthetic,
        )[0],
        sources=[req_source, f"Shift {primary_shift}"],
    )

    if payload.event_type == "vendor_capacity_change" and vendor is not None:
        title = f"Vendor capacity risk — {vendor.name} ({primary_line or primary_shift})"
        cause = "; ".join(vendor_impact["reasons"]) if vendor_impact else payload.reason.strip()
    else:
        emp_dept = emp.department if emp else "Workforce"
        emp_id_label = emp.id if emp else "unknown"
        emp_name_label = emp.name if emp else "Worker"
        emp_role_label = emp.role if emp else "Operator"
        title = f"Workforce staffing gap ({payload.event_type}) — {primary_line or emp_dept} ({emp_id_label})"
        cause = f"{emp_name_label} ({emp_role_label}) {payload.event_type} from {req_source}: {payload.reason.strip()}"

    case = IncidentCase(
        id=case_id,
        case_code=case_code,
        plant_id=plant_id,
        title=title,
        cause=cause,
        primary_domain="workforce",
        domains_involved=["workforce"],
        affected_zones=[line_obj.zone_id] if line_obj else [],
        affected_lines=affected_lines,
        affected_assets=[],
        severity=severity,
        status="Detected",
        priority_score=prio_score,
        priority_rank_label=prio_label,
        priority_breakdown=prio_breakdown,
        confidence=derive_confidence(
            [{"measured": bool(src_ev.id), "quality": "good"}],
            is_synthetic=src_ev.is_synthetic,
        )[0],
        business_impact={
            "currency_code": plant.currency_code,
            "currency_symbol": sym,
            "staffing_gap": coverage["total_gap"] or shortfall,
            "output_loss_uph": out_loss_uph,
            "estimated_total_exposure": est_cost,
            "source_system": req_source,
            "is_synthetic": src_ev.is_synthetic,
        },
        owner_role=owner_role,
        owner_name=owner_name,
        ack_status="Pending",
        ack_due_utc=event_ts + timedelta(seconds=ack_sla_s),
        opened_at_utc=event_ts,
        config_version=plant.config_version,
        is_synthetic=src_ev.is_synthetic,
    )
    db.add(case)
    db.flush()
    _link_case_source_event(case, src_ev)
    if abs_rec is not None:
        abs_rec.case_id = case.id

    evaluate_workforce_candidates(
        db,
        required_skill=eff_skill,
        target_shift=primary_shift,
        target_line_id=primary_line,
        need_loto=need_loto,
        case_id=case.id,
        request_type=f"WF_{payload.event_type.upper()}",
        persist=True,
        plant_id=plant_id,
    )

    ev = create_evidence(
        db,
        case_id=case.id,
        evidence_type="ROSTER",
        source=req_source,
        description=(
            f"Affected shift/line coverage gap={coverage['total_gap']}; "
            f"{len(eligible)} eligible / {len(excluded)} excluded candidates evaluated for {eff_skill}."
        ),
        payload={"affected_coverage": coverage, "vendor_impact": vendor_impact},
        at_utc=event_ts,
    )

    rec_list: list[dict[str, Any]] = []
    rec_id_1 = f"REC-{case_code}-1"
    roster_fresh = _roster_import_is_current(db, plant, get_num_config(tmap, "workforce_roster_max_age_seconds", 0))
    if chosen is not None:
        restricted_type = chosen.restricted_action_type or "reassignment"
        rec_list.append(
            {
                "id": rec_id_1,
                "domain": "workforce",
                "title": f"Advisory: Assign {chosen.name} ({chosen.employee_id}) to {primary_line or primary_shift}",
                "reason": "; ".join(chosen.reasons),
                "evidence_ids": [ev.evidence_code],
                "confidence": derive_confidence(
                    [{"measured": bool(chosen and roster_fresh), "quality": "good" if roster_fresh else "stale"}],
                    is_synthetic=plant.is_synthetic,
                )[0],
                "expected_benefit": f"Restores crew coverage on {primary_line or primary_shift} ({cost_description})",
                "risks_constraints": "Advisory only — overtime, shift moves, and reassignments require human approval; no HRMS write.",
                "owner_role": owner_role,
                "owner_name": owner_name,
                "deadline_utc": deadline.isoformat(),
                "approval_required": True,
                "restricted_action_type": restricted_type,
                "allowed_auto_action": False,
            }
        )
    elif vendor_opt is not None:
        restricted_type = "vendor_dispatch"
        rec_list.append(
            {
                "id": rec_id_1,
                "domain": "workforce",
                "title": f"Advisory: Request standby crew from {vendor_opt['vendor_name']}",
                "reason": vendor_opt["reason"],
                "evidence_ids": [ev.evidence_code],
                "confidence": derive_confidence(
                    [{"measured": bool(vendor_opt), "quality": "good"}],
                    is_synthetic=plant.is_synthetic,
                )[0],
                "expected_benefit": vendor_opt["expected_benefit"],
                "risks_constraints": "Advisory only — external vendor dispatch requires human approval; no VMS write.",
                "owner_role": owner_role,
                "owner_name": owner_name,
                "deadline_utc": deadline.isoformat(),
                "approval_required": True,
                "restricted_action_type": "vendor_dispatch",
                "allowed_auto_action": False,
            }
        )
    else:
        restricted_type = "schedule_change"
        rec_list.append(
            {
                "id": rec_id_1,
                "domain": "workforce",
                "title": f"Advisory: Escalate unfilled staffing gap on {primary_line or primary_shift}",
                "reason": f"No internal candidate met rest/OT/cert rules for {eff_skill} and no vendor buffer was selected.",
                "evidence_ids": [ev.evidence_code],
                "confidence": derive_confidence(
                    [{"measured": False, "quality": "unknown"}],
                    is_synthetic=plant.is_synthetic,
                )[0],
                "expected_benefit": "Enables controlled production schedule adjustment rather than unstaffed operation.",
                "risks_constraints": "Schedule change requires manager approval.",
                "owner_role": owner_role,
                "owner_name": owner_name,
                "deadline_utc": deadline.isoformat(),
                "approval_required": True,
                "restricted_action_type": "schedule_change",
                "allowed_auto_action": False,
            }
        )

    if chosen is not None and vendor_opt is not None:
        rec_list.append(
            {
                "id": f"REC-{case_code}-2",
                "domain": "workforce",
                "title": f"Standby Option: Request contractor cover from {vendor_opt['vendor_name']}",
                "reason": vendor_opt["reason"],
                "evidence_ids": [ev.evidence_code],
                "confidence": derive_confidence(
                    [{"measured": bool(vendor_opt), "quality": "good"}],
                    is_synthetic=plant.is_synthetic,
                )[0],
                "expected_benefit": vendor_opt["expected_benefit"],
                "risks_constraints": "Advisory only — vendor dispatch requires human approval; no VMS write.",
                "owner_role": owner_role,
                "owner_name": owner_name,
                "deadline_utc": deadline.isoformat(),
                "approval_required": True,
                "restricted_action_type": "vendor_dispatch",
                "allowed_auto_action": False,
            }
        )

    case.recommendations = _validate_recommendations(rec_list)
    compared = [
        {
            "option": f"Option A (Recommended): {case.recommendations[0]['title']}",
            "est_downtime_min": 0 if chosen else 20,
            "est_cost_exposure": est_cost,
            "risk": case.recommendations[0]["risks_constraints"],
            "verdict": "Recommended",
        },
        {
            "option": "Option B: Run affected line at reduced crew capacity",
            "est_downtime_min": 20 * shortfall,
            "est_cost_exposure": None,
            "risk": "Output slowdown & SLA slip on active production orders",
            "verdict": "Fallback",
        },
    ]
    if vendor_opt is not None:
        compared.append(
            {
                "option": f"Option C: Vendor standby dispatch ({vendor_opt['vendor_name']})",
                "est_downtime_min": 15,
                "est_cost_exposure": est_cost,
                "risk": vendor_opt["constraints_and_risks"],
                "verdict": "Standby (Approval Required)",
            }
        )
    case.options_compared = compared

    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="workforce",
            finding_type=f"WF_{payload.event_type.upper()}_RISK",
            title=case.title,
            summary=case.recommendations[0]["reason"],
            severity=severity,
            confidence=derive_confidence(
                [{"measured": bool(ev.evidence_code), "quality": "good"}],
                is_synthetic=case.is_synthetic,
            )[0],
            evidence_ids=[ev.evidence_code],
            metrics={
                "event_type": payload.event_type,
                "source_system": req_source,
                "eligible": len(eligible),
                "excluded": len(excluded),
                "chosen": chosen.employee_id if chosen else None,
                "staffing_risk_level": staffing_risk["risk_level"],
                "staffing_risk_score": staffing_risk["risk_score"],
                "affected_total_gap": coverage["total_gap"],
                "confidence_basis": derive_confidence(
                    [{"measured": bool(ev.evidence_code), "quality": "good"}],
                    is_synthetic=case.is_synthetic,
                )[1],
            },
            is_deterministic=True,
            created_at_utc=event_ts,
        )
    )

    _create_work_action_once(
        db,
        case_id=case.id,
        domain="workforce",
        action_kind="wf_replace",
        title=case.recommendations[0]["title"],
        description=case.recommendations[0]["reason"],
        line_id=primary_line,
        employee_id=chosen.employee_id if chosen else None,
        required_skill_code=eff_skill if chosen and not plant.is_synthetic else None,
        requires_loto=need_loto if chosen and not plant.is_synthetic else None,
        owner_role=owner_role,
        owner_name=owner_name,
        requires_approval=True,
        restricted_action_type=restricted_type,
        recommendation_id=rec_id_1,
        expected_benefit=case.recommendations[0]["expected_benefit"],
        risks_constraints=case.recommendations[0]["risks_constraints"],
        confidence=derive_confidence(
            [{"measured": bool(chosen), "quality": "good" if chosen else "unknown"}],
            is_synthetic=plant.is_synthetic,
        )[0],
        status="Pending Approval",
        due_utc=deadline,
        requester_issuer=actor.issuer,
        requester_subject=actor.subject,
        now_utc=event_ts,
    )
    _create_approval_once(
        db,
        case_id=case.id,
        plan_version=1,
        level=0,
        action_scope=f"Approve advisory {restricted_type} for {primary_line or primary_shift}",
        restricted_action_type=restricted_type,
        required_roles=["Workforce Coordinator", "Production Line Supervisor"],
        due_utc=event_ts + timedelta(seconds=lead_sla_s),
        now_utc=event_ts,
    )
    append_case_event(
        db,
        case,
        event_kind=f"workforce_{payload.event_type}",
        to_status="Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"Threshold-crossing {payload.event_type} from '{req_source}' evaluated; gap={coverage['total_gap']}, risk={staffing_risk['risk_level']}.",
        details={"agents_invoked": ["workforce"], "evidence_used": [ev.evidence_code], "affected_coverage": coverage},
        at_utc=event_ts,
    )
    execute_allowed_digital_tool(
        db,
        tool_name="notify_owner",
        plant_id=plant_id,
        case=case,
        actor=actor,
        now_utc=event_ts,
        recommendation_id=rec_id_1,
        params={
            "target_roles": [owner_role, "Production Line Supervisor"],
            "severity": "warn",
            "subject": f"[{prio_label}] {case.case_code}: {case.title}",
            "body": f"Advisory workforce coverage recommendation awaiting human approval (gap={coverage['total_gap']}).",
        },
    )

    res_opened = {
        "outcome": "applied",
        "status": "applied",
        "case_action": "opened",
        "event_type": payload.event_type,
        "source_system": req_source,
        "event_ts_utc": event_ts.isoformat(),
        "threshold_crossed": True,
        "case_id": case.id,
        "case_code": case.case_code,
        "affected_coverage": coverage,
        "vendor_impact": vendor_impact,
        "staffing_risk": staffing_risk,
        "recommendations": case.recommendations,
        "advisory_only": True,
        "external_writes": False,
    }
    src_ev.payload = {**src_payload, "outcome": "applied", "original_response": res_opened}
    recalculate_case_impact_ledger(db, case=case, now_utc=event_ts)
    wfc_coord = record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="RecoveryCoordinator",
        trigger_kind="workforce_change_event",
        started_at_utc=started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        source_event_id=src_ev.id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[r["id"] for r in (case.recommendations or []) if r.get("id")],
        permitted_tools_used=["open_or_correlate_case", "record_evidence", "notify_owner"],
        summary=f"Opened staffing risk case {case.case_code} from {payload.event_type}; restricted actions approval-gated.",
    )
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="WorkforceAgent",
        trigger_kind="workforce_change_event",
        started_at_utc=started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=wfc_coord.id,
        source_event_id=src_ev.id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[r["id"] for r in (case.recommendations or []) if r.get("id")],
        permitted_tools_used=["record_evidence"],
        summary=f"Assessed staffing risk ({staffing_risk['risk_level']}) and candidate eligibility ({len(eligible)} eligible).",
    )
    live_bus.emit_durable(
        db,
        event_type="case_opened",
        data={"plant_id": plant_id, "case_id": case.id, "case_code": case.case_code},
        plant_id=plant_id,
        case_id=case.id,
        source_event_id=src_ev.id,
    )
    db.commit()
    return res_opened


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
    idempotency_key: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    human_reported: bool = True,
    reporter_role: str | None = None,
    reporter_name: str | None = None,
    parent_run_id: str | None = None,
) -> IncidentCase:
    """Entry point for human or read-only panel EHS incidents (unified idempotent workflow)."""
    run_started_utc = utcnow()
    try:
        return _open_ehs_human_case_core(
            db,
            zone_id=zone_id,
            incident_type=incident_type,
            severity=severity,
            description=description,
            actor=actor,
            now_utc=now_utc,
            plant_id=plant_id,
            idempotency_key=idempotency_key,
            source_metadata=source_metadata,
            human_reported=human_reported,
            reporter_role=reporter_role,
            reporter_name=reporter_name,
            parent_run_id=parent_run_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="EhsAgent",
            trigger_kind="ehs_human_report" if human_reported else "ehs_panel_event",
            started_at_utc=run_started_utc,
            parent_run_id=parent_run_id,
            exc=exc,
            summary=f"EHS {'human report' if human_reported else 'panel event'} '{incident_type}' failed before case creation ({type(exc).__name__}).",
        )
        raise


def _open_ehs_human_case_core(
    db: Session,
    *,
    zone_id: str,
    incident_type: str,
    severity: str,
    description: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    idempotency_key: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    human_reported: bool = True,
    reporter_role: str | None = None,
    reporter_name: str | None = None,
    parent_run_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> IncidentCase:
    run_started_utc = run_started_utc or utcnow()
    plant = get_plant(db, plant_id)
    sym = plant.currency_symbol or "₹"
    zone = db.get(Zone, zone_id)
    if not zone or zone.plant_id != plant_id:
        raise ValueError(f"Zone '{zone_id}' not found in plant '{plant_id}'")

    tmap = get_threshold_map(db, plant_id)
    ack_sla_s = int(get_num_config(tmap, "sla_ownership_ack", 300.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    exec_sla_s = int(get_num_config(tmap, "sla_execution", 3600.0))

    idem = idempotency_key or f"ehs-{plant_id}-{zone_id}-{incident_type}-{int(ensure_utc(now_utc).timestamp())}"
    src_ev, dup_resp = _check_idempotency_and_record_source(
        db,
        plant_id=plant_id,
        idempotency_key=idem,
        source_domain="ehs",
        event_type="SAFETY_EMERGENCY" if severity == "Critical" else "SAFETY_HAZARD",
        asset_id=None,
        line_id=zone.line_id,
        zone_id=zone_id,
        employee_id=None,
        now_utc=now_utc,
        config_version=plant.config_version,
        payload={"incident_type": incident_type, "severity": severity, "zone_id": zone_id, "description": description, **(source_metadata or {})},
    )
    if dup_resp is not None and dup_resp.get("case_id"):
        existing = db.get(IncidentCase, dup_resp["case_id"])
        if existing:
            return existing

    if src_ev is None:
        raise ValueError("EHS source event was rejected.")

    corr_s = int(get_num_config(tmap, "correlation_window", 1800.0))
    case, correlation_reason = _find_correlatable_case(
        db,
        plant_id=plant_id,
        asset_id=None,
        line_ids=[],
        zone_id=zone_id,
        exact_zone_only=True,
        now_utc=now_utc,
        corr_window_s=corr_s,
        is_synthetic=src_ev.is_synthetic,
        source_domain="ehs",
    )
    is_correlated = case is not None
    if case is None:
        case_id = str(uuid.uuid4())
        case_code = _next_case_code(db)
    else:
        case_id = case.id
        case_code = case.case_code
    ehs_owner = _owner_name_for_role(db, "Production Line Supervisor", plant_id)
    deadline = ensure_utc(now_utc) + timedelta(seconds=exec_sla_s)

    relevant_agents = _route_relevant_agents(
        domain="ehs",
        event_type="SAFETY_EMERGENCY" if severity == "Critical" else "SAFETY_HAZARD",
        line_ids=[zone.line_id] if zone.line_id else [],
        is_critical=(severity == "Critical"),
    )

    # Advisory response-cost proxy in the plant's configured currency (8 staff-hours).
    est_cost = max(0.0, plant.overtime_hourly_rate or 0.0) * 8.0
    prio_score, prio_label, prio_breakdown = compute_priority_rank(
        plant,
        safety_critical=(severity == "Critical"),
        severity=severity,
        stopped_lines_count=1 if (severity == "Critical" and zone.line_id) else 0,
        output_loss_uph=42.0 if zone.line_id else 0.0,
        max_urgency_weight=1.5,
        est_downtime_min=30 if severity == "Critical" else 10,
        est_cost_exposure=est_cost if severity == "Critical" else est_cost * 0.25,
        confidence=None,
        sources=[f"Human EHS report ({actor.role})", f"Zone {zone_id} ({zone.name})"],
    )

    if not is_correlated or case is None:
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
            confidence=0.0,
            business_impact={
                "currency_code": plant.currency_code,
                "currency_symbol": sym,
                "human_reported": human_reported,
                "live_cctv_claimed": False,
                "estimated_total_exposure": est_cost if severity == "Critical" else 0.0,
                "is_synthetic": src_ev.is_synthetic,
            },
            owner_role="Production Line Supervisor",
            owner_name=ehs_owner,
            ack_status="Pending",
            ack_due_utc=ensure_utc(now_utc) + timedelta(seconds=ack_sla_s),
            is_emergency=(severity == "Critical"),
            opened_at_utc=ensure_utc(now_utc),
            config_version=plant.config_version,
            is_synthetic=src_ev.is_synthetic,
        )
        db.add(case)
    else:
        case.domains_involved = list(dict.fromkeys([*(case.domains_involved or []), *relevant_agents]))
        case.affected_zones = list(dict.fromkeys([*(case.affected_zones or []), zone_id]))
        if zone.line_id:
            case.affected_lines = list(dict.fromkeys([*(case.affected_lines or []), zone.line_id]))
        if severity == "Critical":
            case.severity = "Critical"
            case.is_emergency = True
    db.flush()
    if src_ev:
        _link_case_source_event(case, src_ev)

    inc, ev = create_human_reported_ehs_incident(
        db,
        zone_id=zone_id,
        incident_type=incident_type,
        severity=severity,
        description=description,
        reported_by_role=reporter_role or actor.role,
        reported_by_name=reporter_name or actor.actor_name,
        case_id=case.id,
        now_utc=now_utc,
        plant_id=plant_id,
        is_synthetic=src_ev.is_synthetic,
    )

    rec_id = f"REC-{case_code}-EHS-{inc.ehs_code}"
    restricted_type = "ehs_hazard_clearance"
    ehs_recommendation = _validate_recommendations([
        {
            "id": rec_id,
            "domain": "ehs",
            "title": f"Clear hazard & complete CAPA for {inc.ehs_code} ({zone.name})",
            "reason": f"Human-reported {incident_type} ({severity}): {description}",
            "evidence_ids": [ev.evidence_code],
            "confidence": None,
            "expected_benefit": "Mitigates worker safety risk and closes statutory CAPA with verification evidence",
            "risks_constraints": f"Must follow {inc.emergency_procedure_ref}; certified fire/emergency procedures remain authoritative.",
            "owner_role": "Production Line Supervisor",
            "owner_name": ehs_owner,
            "deadline_utc": deadline.isoformat(),
            "approval_required": True,
            "restricted_action_type": restricted_type,
            "allowed_auto_action": False,
        }
    ])
    case.recommendations = _validate_recommendations([*(case.recommendations or []), *ehs_recommendation])
    ehs_option = {
        "option": "Option A (Recommended): Barricade Zone, Clear Hazard & Complete CAPA",
        "est_downtime_min": 25 if severity == "Critical" else 10,
        "est_cost_exposure": est_cost if severity == "Critical" else 0.0,
        "risk": "Low once cordoned per SOP-EHS-01",
        "verdict": "Recommended",
    }
    case.options_compared = [*(case.options_compared or []), ehs_option]

    db.add(
        AgentFinding(
            id=str(uuid.uuid4()),
            case_id=case.id,
            domain="ehs",
            finding_type="HUMAN_REPORTED_EHS",
            title=f"{inc.ehs_code}: {incident_type}",
            summary=f"{description}. Certified procedure authoritative: {inc.emergency_procedure_ref}.",
            severity=severity,
            confidence=0.0,
            evidence_ids=[ev.evidence_code],
            metrics={
                "zone_id": zone_id,
                "capa_status": inc.capa_status,
                "confidence_basis": "reported_unverified",
            },
            is_deterministic=True,
            created_at_utc=ensure_utc(now_utc),
        )
    )

    ehs_action = _create_work_action_once(
        db,
        case_id=case.id,
        domain="ehs",
        action_kind="ehs_capa",
        title=ehs_recommendation[0]["title"],
        description=f"Follow {inc.emergency_procedure_ref}. Document clearance evidence.",
        line_id=zone.line_id,
        owner_role="Production Line Supervisor",
        owner_name=ehs_owner,
        requires_approval=True,
        restricted_action_type=restricted_type,
        recommendation_id=rec_id,
        expected_benefit=ehs_recommendation[0]["expected_benefit"],
        risks_constraints=ehs_recommendation[0]["risks_constraints"],
        confidence=ehs_recommendation[0]["confidence"],
        status="Pending Approval",
        due_utc=deadline,
        requester_issuer=actor.issuer,
        requester_subject=actor.subject,
        now_utc=now_utc,
    )
    _create_approval_once(
        db,
        case_id=case.id,
        plan_version=1,
        level=0,
        action_scope=f"EHS corrective action & CAPA ({inc.ehs_code})",
        restricted_action_type=restricted_type,
        required_roles=["Production Line Supervisor", "Production Line Supervisor"],
        due_utc=ensure_utc(now_utc) + timedelta(seconds=lead_sla_s),
        now_utc=now_utc,
        action_id=ehs_action.id,
    )
    append_case_event(
        db,
        case,
        event_kind="ehs_correlated" if is_correlated else "ehs_reported",
        to_status=None if is_correlated else "Pending Approval",
        actor_role=actor.role,
        actor_name=actor.actor_name,
        summary=f"EHS incident {inc.ehs_code} logged with evidence {ev.evidence_code}.",
        details={
            "agents_invoked": relevant_agents,
            "evidence_used": [ev.evidence_code],
            "correlated": is_correlated,
            "correlation_reason": correlation_reason if is_correlated else None,
            "source_event_id": src_ev.id if src_ev else None,
        },
        at_utc=now_utc,
    )
    execute_allowed_digital_tool(
        db,
        tool_name="notify_owner",
        plant_id=plant_id,
        case=case,
        actor=actor,
        now_utc=now_utc,
        recommendation_id=rec_id,
        params={
            "target_roles": ["Production Line Supervisor", "Production Line Supervisor"],
            "severity": "critical" if severity == "Critical" else "warn",
            "subject": f"[{prio_label}] {case.case_code}: EHS {inc.ehs_code} {incident_type}",
            "body": f"Human-reported EHS incident {inc.ehs_code} logged in {zone.name}. SOP-EHS-01 authoritative.",
        },
    )
    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    if is_correlated:
        _rank_and_persist_case_recovery_plan(db, case=case, now_utc=now_utc, source_event_id=src_ev.id if src_ev else None)
    ehs_coord = record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="RecoveryCoordinator",
        trigger_kind="ehs_human_report" if human_reported else "ehs_panel_event",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=parent_run_id,
        source_event_id=src_ev.id if src_ev else None,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[rec_id],
        permitted_tools_used=["open_or_correlate_case", "record_evidence", "notify_owner"],
        summary=(
            f"Correlated EHS incident {inc.ehs_code} to case {case.case_code}; approval required for clearance."
            if is_correlated
            else f"Opened EHS case {case.case_code} ({inc.ehs_code}) from human report; approval required for clearance."
        ),
    )
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="EhsAgent",
        trigger_kind="ehs_human_report",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="succeeded",
        parent_run_id=ehs_coord.id,
        source_event_id=src_ev.id if src_ev else None,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        evidence_ids=[ev.evidence_code],
        recommendation_ids=[rec_id],
        permitted_tools_used=["record_evidence"],
        summary=f"Logged human-reported EHS incident {inc.ehs_code} with {inc.emergency_procedure_ref}.",
    )
    live_bus.emit_durable(
        db,
        event_type="ehs_incident_opened",
        data={"plant_id": plant_id, "case_id": case.id, "ehs_code": inc.ehs_code},
        plant_id=plant_id,
        case_id=case.id,
        source_event_id=src_ev.id if src_ev else None,
    )
    db.commit()
    return case


def acknowledge_case(
    db: Session,
    case_id: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str | None = None,
) -> IncidentCase:
    case = db.get(IncidentCase, case_id)
    if not case or (plant_id and case.plant_id != plant_id):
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
    live_bus.emit_durable(
        db,
        event_type="case_acknowledged",
        data={"plant_id": case.plant_id, "case_id": case.id, "case_code": case.case_code, "by": actor.role},
        plant_id=case.plant_id,
        case_id=case.id,
    )
    db.commit()
    return case


def check_and_escalate_slas(
    db: Session,
    now_utc: datetime,
    plant_id: str = "PL-01",
    *,
    parent_run_id: str | None = None,
    trigger_kind: str = "sla_sweep",
    emit_when_idle: bool = True,
) -> list[dict[str, Any]]:
    """
    Idempotently check acknowledgement, approval, and work-action SLA deadlines.
    Repeated calls never duplicate escalations, approvals, notifications, or actions.
    """
    run_started_utc = utcnow()
    try:
        return _check_and_escalate_slas_core(
            db,
            now_utc,
            plant_id=plant_id,
            parent_run_id=parent_run_id,
            trigger_kind=trigger_kind,
            emit_when_idle=emit_when_idle,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="SlaMonitorAgent",
            trigger_kind=trigger_kind,
            started_at_utc=run_started_utc,
            parent_run_id=parent_run_id,
            exc=exc,
            summary=f"SLA sweep failed before completion ({type(exc).__name__}).",
        )
        raise


def _check_and_escalate_slas_core(
    db: Session,
    now_utc: datetime,
    plant_id: str = "PL-01",
    *,
    parent_run_id: str | None = None,
    trigger_kind: str = "sla_sweep",
    emit_when_idle: bool = True,
    run_started_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    started_utc = run_started_utc or utcnow()
    escalated_events: list[dict[str, Any]] = []
    notif_emitted = False
    open_cases = db.scalars(
        select(IncidentCase).where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.status != "Closed",
        )
    ).all()
    tmap = get_threshold_map(db, plant_id)
    mgr_sla_s = int(get_num_config(tmap, "sla_manager_approval", 1800.0))
    now_u = ensure_utc(now_utc)

    for case in open_cases:
        # 1. Overdue owner acknowledgement
        if case.ack_status == "Pending" and case.ack_due_utc and now_u > ensure_utc(case.ack_due_utc):
            case.ack_status = "Breached"
            case.escalated = True
            prev_lvl = case.approval_level
            case.approval_level = min(2, case.approval_level + 1)
            target_role = ["Production Line Supervisor", "Plant Manager", "Plant Manager"][case.approval_level]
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
                at_utc=now_u,
            )
            notif_emitted = (
                _emit_owner_notification_once(
                    db,
                    plant_id=plant_id,
                    case_id=case.id,
                    target_roles=[target_role, "Plant Manager"],
                    severity="critical",
                    subject=f"ESCALATION: {case.case_code} missed owner acknowledgement",
                    body=f"Case escalated to {target_role} due to missed acknowledgement timer.",
                    now_utc=now_u,
                )
                or notif_emitted
            )
            pend_appr = db.scalar(
                select(ApprovalRecord).where(ApprovalRecord.case_id == case.id, ApprovalRecord.status == "Pending")
            )
            if pend_appr:
                pend_appr.level = case.approval_level
                pend_appr.required_roles = [target_role, "Plant Manager"] if case.approval_level == 1 else ["Plant Manager"]
                pend_appr.due_utc = now_u + timedelta(seconds=mgr_sla_s)
            log_audit(
                db,
                plant_id=plant_id,
                case_id=case.id,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                kind="escalation",
                message=f"{case.case_code} escalated to {target_role} (missed owner acknowledgement).",
                at_utc=now_u,
            )
            escalated_events.append({"case_id": case.id, "case_code": case.case_code, "to_role": target_role, "reason": "missed_ack"})

        # 2. Overdue pending approval SLA (independent from acknowledgement deadlines).
        # Move an overdue approval to the next authority level while preserving history,
        # or renew the Plant Manager deadline when already at the top level.
        pending_approvals = db.scalars(
            select(ApprovalRecord)
            .where(ApprovalRecord.case_id == case.id, ApprovalRecord.status == "Pending")
            .order_by(desc(ApprovalRecord.created_at_utc))
        ).all()
        pending_approval = next(
            (
                approval
                for approval in pending_approvals
                if approval.due_utc and now_u > ensure_utc(approval.due_utc)
            ),
            None,
        )
        if (
            pending_approval
            and pending_approval.due_utc
            and now_u > ensure_utc(pending_approval.due_utc)
        ):
            previous_level = pending_approval.level
            missed_due_utc = ensure_utc(pending_approval.due_utc)
            next_level = min(2, max(case.approval_level, pending_approval.level) + 1)
            target_role = ["Production Line Supervisor", "Plant Manager", "Plant Manager"][next_level]
            case.approval_level = next_level
            case.escalated = True

            if next_level > previous_level:
                pending_approval.status = "Escalated"
                db.flush()
                db.add(
                    ApprovalRecord(
                        id=str(uuid.uuid4()),
                        case_id=case.id,
                        plan_version=pending_approval.plan_version,
                        level=next_level,
                        action_scope=pending_approval.action_scope,
                        restricted_action_type=pending_approval.restricted_action_type,
                        action_id=pending_approval.action_id,
                        plan_snapshot_hash=pending_approval.plan_snapshot_hash,
                        policy_version=pending_approval.policy_version,
                        required_roles=list(dict.fromkeys([target_role, "Plant Manager"])) if next_level == 1 else ["Plant Manager"],
                        status="Pending",
                        due_utc=now_u + timedelta(seconds=mgr_sla_s),
                        created_at_utc=now_u,
                    )
                )
            else:
                pending_approval.required_roles = ["Plant Manager"]
                pending_approval.due_utc = now_u + timedelta(seconds=mgr_sla_s)

            append_case_event(
                db,
                case,
                event_kind="approval_sla_escalated",
                to_status="Escalated" if case.status == "Pending Approval" else None,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                summary=(
                    f"Approval SLA missed (due {missed_due_utc.isoformat()}); "
                    f"restricted action escalated to level {next_level} ({target_role})."
                ),
                at_utc=now_u,
            )
            notif_emitted = (
                _emit_owner_notification_once(
                    db,
                    plant_id=plant_id,
                    case_id=case.id,
                    target_roles=[target_role] if target_role == "Plant Manager" else [target_role, "Plant Manager"],
                    severity="critical",
                    subject=f"ESCALATION L{next_level}: {case.case_code} approval overdue",
                    body=f"Restricted action approval escalated to {target_role} after its SLA expired.",
                    now_utc=now_u,
                )
                or notif_emitted
            )
            log_audit(
                db,
                plant_id=plant_id,
                case_id=case.id,
                actor_role="SLA Monitor",
                actor_name="Escalation Timer",
                kind="approval_escalation",
                message=f"{case.case_code} approval escalated to {target_role} after missing its SLA.",
                at_utc=now_u,
            )
            escalated_events.append(
                {"case_id": case.id, "case_code": case.case_code, "to_role": target_role, "reason": "missed_approval"}
            )

        # 3. Overdue active work actions (notify once per action)
        overdue_acts = db.scalars(
            select(WorkAction).where(
                WorkAction.case_id == case.id,
                WorkAction.status.in_(["Assigned", "In Progress"]),
                WorkAction.due_utc.is_not(None),
            )
        ).all()
        for act in overdue_acts:
            if act.due_utc and now_u > ensure_utc(act.due_utc):
                subj = f"OVERDUE ACTION: {act.action_code} ({case.case_code})"
                already = db.scalar(select(Notification.id).where(Notification.case_id == case.id, Notification.subject == subj))
                if not already:
                    notif_emitted = (
                        _emit_owner_notification_once(
                            db,
                            plant_id=plant_id,
                            case_id=case.id,
                            target_roles=[act.owner_role, "Production Line Supervisor", "Production Line Supervisor"],
                            severity="warn",
                            subject=subj,
                            body=f"Action '{act.title}' passed deadline.",
                            now_utc=now_u,
                        )
                        or notif_emitted
                    )
                    append_case_event(
                        db,
                        case,
                        event_kind="action_overdue",
                        to_status=None,
                        actor_role="SLA Monitor",
                        actor_name="Execution Timer",
                        summary=f"Work action {act.action_code} overdue (assigned to {act.owner_name}).",
                        at_utc=now_u,
                    )
                    escalated_events.append({"case_id": case.id, "case_code": case.case_code, "action_code": act.action_code, "reason": "action_overdue"})

    if escalated_events:
        unique_case_ids = list(dict.fromkeys(e["case_id"] for e in escalated_events))
        sla_tools = ["notify_owner"] if notif_emitted else []
        if len(unique_case_ids) == 1:
            record_agent_run(
                db,
                plant_id=plant_id,
                agent_name="SlaMonitorAgent",
                trigger_kind=trigger_kind,
                started_at_utc=started_utc,
                ended_at_utc=utcnow(),
                status="succeeded",
                parent_run_id=parent_run_id,
                case_id=unique_case_ids[0],
                decision_mode="deterministic",
                model_used=False,
                permitted_tools_used=sla_tools,
                summary=f"SLA sweep escalated {len(escalated_events)} breach(es) on {escalated_events[0]['case_code']}.",
            )
        else:
            sweep_run = record_agent_run(
                db,
                plant_id=plant_id,
                agent_name="SlaMonitorAgent",
                trigger_kind=trigger_kind,
                started_at_utc=started_utc,
                ended_at_utc=utcnow(),
                status="succeeded",
                parent_run_id=parent_run_id,
                decision_mode="deterministic",
                model_used=False,
                permitted_tools_used=sla_tools,
                summary=f"SLA sweep escalated {len(escalated_events)} breach(es) across {len(unique_case_ids)} cases.",
            )
            for cid in unique_case_ids:
                cid_events = [e for e in escalated_events if e["case_id"] == cid]
                record_agent_run(
                    db,
                    plant_id=plant_id,
                    agent_name="SlaMonitorAgent",
                    trigger_kind=trigger_kind,
                    started_at_utc=started_utc,
                    ended_at_utc=utcnow(),
                    status="succeeded",
                    parent_run_id=sweep_run.id,
                    case_id=cid,
                    decision_mode="deterministic",
                    model_used=False,
                    permitted_tools_used=sla_tools,
                    summary=f"Escalated {len(cid_events)} SLA breach(es) on {cid_events[0]['case_code']}.",
                )
        live_bus.emit_durable(
            db,
            event_type="sla_escalated",
            data={"plant_id": plant_id, "events": escalated_events},
            plant_id=plant_id,
            case_id=unique_case_ids[0] if len(unique_case_ids) == 1 else None,
        )
        db.commit()
    elif emit_when_idle:
        record_agent_run(
            db,
            plant_id=plant_id,
            agent_name="SlaMonitorAgent",
            trigger_kind=trigger_kind,
            started_at_utc=started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=parent_run_id,
            decision_mode="deterministic",
            model_used=False,
            summary=f"Checked {len(open_cases)} open case(s); 0 SLA escalations triggered.",
        )
        if parent_run_id is None:
            db.commit()
    return escalated_events


def decide_approval(
    db: Session,
    *,
    case_id: str,
    decision: str,
    comment: str,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str | None = None,
    approval_id: str | None = None,
) -> IncidentCase:
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id).with_for_update())
    if not case or (plant_id and case.plant_id != plant_id):
        raise ValueError("Case not found")
    pending_stmt = select(ApprovalRecord).where(
        ApprovalRecord.case_id == case.id,
        ApprovalRecord.status == "Pending",
    )
    if approval_id:
        pending_stmt = pending_stmt.where(ApprovalRecord.id == approval_id)
    pending_stmt = pending_stmt.with_for_update()
    pending_approvals = db.scalars(
        pending_stmt.order_by(desc(ApprovalRecord.plan_version), desc(ApprovalRecord.level), desc(ApprovalRecord.created_at_utc))
    ).all()
    if approval_id and not pending_approvals:
        raise ValueError("Pending approval not found for this case.")
    if not approval_id and len(pending_approvals) > 1:
        raise ValueError("Multiple actions need approval. Provide approval_id to decide one action at a time.")
    appr = pending_approvals[0] if pending_approvals else None
    if not appr:
        latest_appr = db.scalar(
            select(ApprovalRecord)
            .where(ApprovalRecord.case_id == case.id)
            .order_by(desc(ApprovalRecord.plan_version), desc(ApprovalRecord.level), desc(ApprovalRecord.created_at_utc))
        )
        blocked_case_states = {"Pending Approval", "Revision Requested", "Rejected", "Escalated"}
        if (
            decision == "approve"
            and latest_appr is not None
            and latest_appr.status == "Approved"
            and case.status not in blocked_case_states
        ):
            newer_or_revised = db.scalar(
                select(ApprovalRecord.id).where(
                    ApprovalRecord.case_id == case.id,
                    ApprovalRecord.plan_version >= latest_appr.plan_version,
                    ApprovalRecord.status.in_(["Revision Requested", "Rejected", "Escalated"]),
                )
            )
            if not newer_or_revised:
                assert_can_approve(
                    actor.role,
                    latest_appr.level,
                    latest_appr.required_roles,
                    case.domains_involved,
                    db=db,
                    plant_id=case.plant_id,
                )
                return case
        raise ValueError("No pending approval found on the active plan (it may have been revised, rejected, or escalated).")

    assert_can_approve(
        actor.role,
        appr.level,
        appr.required_roles,
        case.domains_involved,
        db=db,
        plant_id=case.plant_id,
    )
    if not appr.action_id or not appr.plan_snapshot_hash:
        raise ValueError("This legacy approval is not bound to an action snapshot. Request a new action approval.")
    approved_action = db.get(WorkAction, appr.action_id)
    if not approved_action or approved_action.case_id != case.id:
        raise ValueError("Approved action is no longer available on this case.")
    if actor.auth_mode == "oidc" and (not actor.issuer or not actor.subject):
        raise ValueError("Approval requires a stable authenticated issuer and subject.")
    if (not case.is_synthetic and approved_action.domain != "workforce"
            and approved_action.employee_id and not approved_action.assigned_executor_subject):
        raise ValueError("Approval blocked because the live action assignee has no unique active identity mapping.")
    if not case.is_synthetic and not approved_action.requested_by_subject:
        raise ValueError("Approval blocked because the live action requester has no stable identity mapping.")
    if _action_plan_snapshot_hash(approved_action) != appr.plan_snapshot_hash:
        appr.status = "Rejected"
        appr.decision_comment = "Plan changed after approval request. A new approval is required."
        appr.decided_by_role = "Approval Gate"
        appr.decided_by_name = "Snapshot Validator"
        appr.decided_at_utc = ensure_utc(now_utc)
        db.commit()
        raise ValueError("Action plan changed after approval was requested. Submit a new approval for the updated action.")
    if (
        (actor.issuer and actor.subject and
         approved_action.assigned_executor_issuer == actor.issuer and
         approved_action.assigned_executor_subject == actor.subject)
        or (actor.employee_id and actor.employee_id == approved_action.employee_id
            and approved_action.domain != "workforce")
        or (actor.auth_mode == "demo" and actor.is_synthetic_role_switch
            and approved_action.owner_name.strip().casefold() == actor.actor_name.strip().casefold())
    ):
        raise ValueError("The action owner cannot approve their own request.")
    if (actor.issuer and actor.subject
            and approved_action.requested_by_issuer == actor.issuer
            and approved_action.requested_by_subject == actor.subject):
        raise ValueError("The action requester cannot approve their own request.")

    policy = get_action_policy(db, case.plant_id, appr.restricted_action_type)
    if not policy or not policy.approver_roles or policy.tier < 2:
        raise ValueError("Current restricted-action policy is missing or does not require human approval.")
    if appr.policy_version != policy.version:
        raise ValueError("Restricted-action policy changed after approval was requested. Submit a new approval.")

    tmap = get_threshold_map(db, case.plant_id)
    max_rev = int(get_num_config(tmap, "max_plan_revisions", 2.0))
    lead_sla_s = int(get_num_config(tmap, "sla_supervisor_approval", 600.0))
    mgr_sla_s = int(get_num_config(tmap, "sla_manager_approval", 1800.0))

    if decision == "approve":
        _assert_live_safety_verdict(db, action=approved_action, case=case, now_utc=utcnow())
        appr.status = "Approved"
        appr.decided_by_role = actor.role
        appr.decided_by_name = actor.actor_name
        appr.decision_comment = comment
        appr.decided_at_utc = ensure_utc(now_utc)
        approved_action.status = "Assigned"
        if approved_action.employee_id:
            emp = db.get(Employee, approved_action.employee_id)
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
        next_role = ["Production Line Supervisor", "Production Line Supervisor", "Plant Manager"][case.approval_level]
        db.add(
            ApprovalRecord(
                id=str(uuid.uuid4()),
                case_id=case.id,
                plan_version=appr.plan_version,
                level=case.approval_level,
                action_scope=appr.action_scope,
                restricted_action_type=appr.restricted_action_type,
                action_id=appr.action_id,
                plan_snapshot_hash=appr.plan_snapshot_hash,
                policy_version=appr.policy_version,
                required_roles=[next_role, "Plant Manager"] if case.approval_level == 1 else ["Plant Manager"],
                status="Pending",
                due_utc=ensure_utc(now_utc) + timedelta(seconds=mgr_sla_s),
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
            next_role = ["Production Line Supervisor", "Production Line Supervisor", "Plant Manager"][case.approval_level]
            db.add(
                ApprovalRecord(
                    id=str(uuid.uuid4()),
                    case_id=case.id,
                    plan_version=appr.plan_version + 1,
                    level=case.approval_level,
                    action_scope=appr.action_scope,
                    restricted_action_type=appr.restricted_action_type,
                    action_id=appr.action_id,
                    plan_snapshot_hash=appr.plan_snapshot_hash,
                    policy_version=appr.policy_version,
                    required_roles=[next_role, "Plant Manager"] if case.approval_level == 1 else ["Plant Manager"],
                    status="Pending",
                    due_utc=ensure_utc(now_utc) + timedelta(seconds=mgr_sla_s),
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
                    action_id=appr.action_id,
                    plan_snapshot_hash=appr.plan_snapshot_hash,
                    policy_version=appr.policy_version,
                    required_roles=appr.required_roles,
                    status="Pending",
                    due_utc=ensure_utc(now_utc)
                    + timedelta(seconds=mgr_sla_s if appr.level >= 1 else lead_sla_s),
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

    appr.decided_by_issuer = actor.issuer
    appr.decided_by_subject = actor.subject

    log_audit(
        db,
        plant_id=case.plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        kind="approval",
        message=f"{case.case_code} approval decision '{decision}' by {actor.role}: {comment}",
        at_utc=now_utc,
    )
    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    if (case.business_impact or {}).get("recovery_option_plan"):
        _rank_and_persist_case_recovery_plan(db, case=case, now_utc=now_utc)
    live_bus.emit_durable(
        db,
        event_type="approval_decided",
        data={"plant_id": case.plant_id, "case_id": case.id, "decision": decision, "status": case.status},
        plant_id=case.plant_id,
        case_id=case.id,
    )
    db.commit()
    return case


def record_work_action(
    db: Session,
    *,
    action_id: str,
    operation: str,
    note: str,
    actor: ActorContext,
    now_utc: datetime,
    evidence_desc: str | None = None,
    plant_id: str | None = None,
) -> WorkAction:
    action_ref = db.get(WorkAction, action_id)
    if not action_ref:
        raise ValueError("Work action not found")
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == action_ref.case_id).with_for_update())
    action = db.scalar(select(WorkAction).where(WorkAction.id == action_id).with_for_update())
    if not action:
        raise ValueError("Work action not found")
    if not case or (plant_id and case.plant_id != plant_id):
        raise ValueError("Parent case not found")
    assert_can_execute(
        actor.role, action.domain, db=db, plant_id=case.plant_id,
        action_kind=action.restricted_action_type or action.action_kind,
    )

    if actor.auth_mode == "oidc" and action.employee_id and action.domain != "workforce":
        if actor.employee_id and actor.employee_id != action.employee_id:
            raise ValueError("Only the assigned employee may execute this action.")
        if not actor.employee_id and (
            not action.assigned_executor_subject
            or action.assigned_executor_issuer != actor.issuer
            or action.assigned_executor_subject != actor.subject
        ):
            raise ValueError("A stable identity mapping to the assigned employee is required to execute this action.")
    if (actor.auth_mode == "oidc" and action.assigned_executor_subject
            and (action.assigned_executor_issuer != actor.issuer or action.assigned_executor_subject != actor.subject)):
        raise ValueError("Only the identity assigned to this action may execute it.")

    forbidden_controls = {"plc_write", "scada_control", "interlock_override", "cctv_stream"}
    if action.action_kind in forbidden_controls or action.restricted_action_type in forbidden_controls:
        raise ValueError("Advisory-only policy blocks control writes or camera surveillance actions.")

    if action.status == "Pending Approval":
        raise ValueError("Work action requires human approval before execution.")

    is_restricted = action.requires_approval or (
        action.restricted_action_type in AGENT_TOOLS_POLICY["human_approval_required"]
    )
    if is_restricted and operation in {"start", "complete"}:
        approved_rec = db.scalar(
            select(ApprovalRecord).where(
                ApprovalRecord.action_id == action.id,
                ApprovalRecord.status == "Approved",
            )
        )
        if not approved_rec or not approved_rec.plan_snapshot_hash:
            raise ValueError(
                f"Backend tool policy blocks '{action.restricted_action_type or 'restricted'}' without an action-bound approval."
            )
        current_policy = get_action_policy(db, case.plant_id, action.restricted_action_type or "")
        if (not current_policy or current_policy.tier < 2 or not current_policy.approver_roles
                or approved_rec.policy_version != current_policy.version):
            raise ValueError("Current restricted-action policy is missing or changed after approval.")
        if approved_rec.plan_snapshot_hash != _action_plan_snapshot_hash(action):
            raise ValueError("Action details changed after approval. Request approval for the current action plan.")

    if operation in {"start", "complete"} and action.depends_on_action_ids:
        dependencies = db.scalars(
            select(WorkAction).where(
                WorkAction.id.in_(action.depends_on_action_ids),
                WorkAction.case_id == case.id,
            )
        ).all()
        dependency_statuses = {dependency.id: dependency.status for dependency in dependencies}
        incomplete = [
            dependency_id
            for dependency_id in action.depends_on_action_ids
            if dependency_statuses.get(dependency_id) != "Completed"
        ]
        if incomplete:
            raise ValueError(
                "Work action is blocked until prerequisite actions are completed: " + ", ".join(incomplete)
            )

    if operation == "start":
        if action.status == "In Progress":
            return action
        if action.status != "Assigned":
            raise ValueError(f"Cannot start action in status '{action.status}'")
        from app.agentic.safety_critic import build_execution_authorization

        auth = build_execution_authorization(
            db, case=case, action=action, actor=actor, now_utc=now_utc,
        )
        _assert_live_safety_verdict(db, action=action, case=case, now_utc=utcnow())
        action.status = "In Progress"
        action.started_at_utc = action.started_at_utc or ensure_utc(now_utc)
        action.started_by_issuer = actor.issuer
        action.started_by_subject = actor.subject
        notes = list(action.notes or [])
        notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": note or "Work started under LOTO."})
        action.notes = notes
        if action.asset_id:
            asset = db.get(UtilityAsset, action.asset_id)
            if asset and asset.plant_id == case.plant_id:
                asset.state = "action"
        append_case_event(
            db,
            case,
            event_kind="execution_started",
            to_status="In Execution",
            actor_role=actor.role,
            actor_name=actor.actor_name,
            summary=f"Action {action.action_code} started by {actor.actor_name} ({actor.role}).",
            details={
                "action_id": action.id,
                "plan_snapshot_hash": auth.plan_snapshot_hash,
                "policy_version": auth.policy_version,
                "safety_verdict": auth.safety_verdict,
                "approval_id": auth.approval_id,
            },
            at_utc=now_utc,
        )
    elif operation == "note":
        if action.status not in {"Assigned", "In Progress"}:
            raise ValueError(f"Cannot add work notes in status '{action.status}'.")
        notes = list(action.notes or [])
        notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": note})
        action.notes = notes
    elif operation == "complete":
        if action.status == "Completed":
            return action
        if action.status != "In Progress":
            raise ValueError(f"Cannot complete action in status '{action.status}'; start it first.")
        action.status = "Completed"
        action.completed_at_utc = ensure_utc(now_utc)
        action.completed_by_issuer = actor.issuer
        action.completed_by_subject = actor.subject
        commitment = db.scalar(
            select(ActionCommitment).where(ActionCommitment.work_action_id == action.id)
        )
        if commitment:
            commitment.status = "Completed"
            commitment.completion_evidence = evidence_desc or note or action.title
            commitment.updated_at_utc = ensure_utc(now_utc)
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
            if emp and emp.plant_id == case.plant_id and emp.assigned_case_id == case.id:
                emp.assigned_case_id = None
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
        if action.status == "Failed":
            return action
        if action.status not in {"Assigned", "In Progress"}:
            raise ValueError(f"Cannot fail action in status '{action.status}'.")
        action.status = "Failed"
        commitment = db.scalar(
            select(ActionCommitment).where(ActionCommitment.work_action_id == action.id)
        )
        if commitment:
            commitment.status = "Cancelled"
            commitment.updated_at_utc = ensure_utc(now_utc)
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
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        kind="action",
        message=f"{action.action_code} {operation} by {actor.role}: {note}",
        at_utc=now_utc,
    )
    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    if (case.business_impact or {}).get("recovery_option_plan"):
        _rank_and_persist_case_recovery_plan(db, case=case, now_utc=now_utc)
    live_bus.emit_durable(
        db,
        event_type="action_updated",
        data={"plant_id": case.plant_id, "case_id": case.id, "action_id": action.id, "status": action.status},
        plant_id=case.plant_id,
        case_id=case.id,
    )
    db.commit()
    return action


def run_recovery_verification(
    db: Session,
    *,
    case_id: str,
    now_utc: datetime,
    actor: ActorContext,
    plant_id: str | None = None,
    parent_run_id: str | None = None,
    source_event_id: str | None = None,
) -> dict[str, Any]:
    run_started_utc = utcnow()
    case = db.get(IncidentCase, case_id)
    resolved_plant = plant_id or (case.plant_id if case else None)
    try:
        return _run_recovery_verification_core(
            db,
            case_id=case_id,
            now_utc=now_utc,
            actor=actor,
            plant_id=plant_id,
            parent_run_id=parent_run_id,
            source_event_id=source_event_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        if resolved_plant:
            record_failed_agent_run_isolated(
                plant_id=resolved_plant,
                agent_name="VerificationOrchestrator",
                trigger_kind="recovery_verification",
                started_at_utc=run_started_utc,
                parent_run_id=parent_run_id,
                source_event_id=source_event_id,
                case_id=case.id if (case and case.plant_id == resolved_plant) else None,
                exc=exc,
                summary=f"Recovery verification failed before completion ({type(exc).__name__}).",
            )
        raise


def _run_recovery_verification_core(
    db: Session,
    *,
    case_id: str,
    now_utc: datetime,
    actor: ActorContext,
    plant_id: str | None = None,
    parent_run_id: str | None = None,
    source_event_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> dict[str, Any]:
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id).with_for_update())
    if not case or (plant_id and case.plant_id != plant_id):
        raise ValueError("Case not found")

    if case.status == "Closed":
        return {"status": "Closed", "duplicate": True, "case_id": case.id}
    from app.detection.telemetry import telemetry_verification_blockers

    blockers = telemetry_verification_blockers(db, case=case, now_utc=utcnow())
    if blockers:
        return {
            "status": case.status, "case_id": case.id, "deferred": "sentinel_recovery_unverified",
            "blocking_checks": blockers,
        }
    run_started_utc = run_started_utc or utcnow()
    live = not case.is_synthetic
    tmap = get_threshold_map(db, case.plant_id)
    max_retries = int(get_num_config(tmap, "max_verification_retries", 2.0))
    window = None
    if live:
        if case.plant_head_hold:
            return {"status": case.status, "deferred": "plant_manager_hold", "case_id": case.id}
        now_utc = ensure_utc(run_started_utc)
        min_interval = get_num_config(tmap, "recovery_min_check_interval_seconds", 0)
        latest_check = db.scalar(select(func.max(VerificationRecord.verified_at_utc)).where(
            VerificationRecord.case_id == case.id,
        ))
        if latest_check and (now_utc - ensure_utc(latest_check)).total_seconds() < min_interval:
            return {"status": case.status, "deferred": "verification_rate_limited", "case_id": case.id}
        window = db.scalar(select(RecoveryVerificationWindow).where(
            RecoveryVerificationWindow.case_id == case.id, RecoveryVerificationWindow.status == "observing",
        ))

    case.verification_attempts += 1
    att = case.verification_attempts

    ut_ok, ut_stale_blocked, ut_checks, ut_expl = (
        verify_equipment_recovery(db, case.affected_assets or [], now_utc, case.plant_id, clear_alarm_state=not live)
        if case.primary_domain == "utilities" or db.scalar(select(Alarm.id).where(
            Alarm.plant_id == case.plant_id, Alarm.case_id == case.id,
        ).limit(1)) or (not live and ("utilities" in (case.domains_involved or []) or case.affected_assets))
        else (True, False, [{"name": "No utility equipment attached", "ok": True, "detail": "N/A"}], "Not applicable")
    )
    case.equipment_recovered = ut_ok
    db.add(
        VerificationRecord(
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
    )

    prod_ok, prod_checks, next_inv = verify_production_recovery(db, case.affected_lines or [], case.plant_id, now_utc=now_utc)
    case.production_recovered = prod_ok
    case.next_investigation = next_inv if (ut_ok and not prod_ok) else None
    db.add(
        VerificationRecord(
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
    )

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

    wf_ok = True
    wf_expl = "Not applicable"
    is_wf_scope = (case.primary_domain == "workforce") or bool(
        db.scalar(
            select(SourceEvent.id).where(
                SourceEvent.case_id == case.id,
                SourceEvent.source_domain == "workforce",
            )
        )
    )
    if is_wf_scope:
        wf_ok, wf_checks, wf_expl = verify_workforce_coverage_recovery(db, case=case, now_utc=now_utc)
        db.add(
            VerificationRecord(
                id=str(uuid.uuid4()),
                case_id=case.id,
                attempt=att,
                domain="workforce",
                check_category="workforce_coverage",
                status="Passed" if wf_ok else "Failed",
                checks=wf_checks,
                explanation=wf_expl,
                verified_at_utc=ensure_utc(now_utc),
            )
        )

    # During explicit verification only: if staffing recovered via a verified return/vendor recovery event
    # and no workforce cover action was ever approved or started, supersede the unneeded cover draft cleanly.
    if is_wf_scope and wf_ok and ut_ok and prod_ok and ehs_ok:
        has_recovery_reassess = bool(
            db.scalar(
                select(CaseEvent.id).where(
                    CaseEvent.case_id == case.id,
                    CaseEvent.event_kind == "workforce_recovery_reassessed",
                )
            )
        )
        wf_executed = bool(
            db.scalar(
                select(WorkAction.id).where(
                    WorkAction.case_id == case.id,
                    WorkAction.domain == "workforce",
                    WorkAction.status.in_(["Assigned", "In Progress", "Completed"]),
                )
            )
        )
        if has_recovery_reassess and not wf_executed:
            for act in db.scalars(
                select(WorkAction).where(
                    WorkAction.case_id == case.id,
                    WorkAction.domain == "workforce",
                    WorkAction.status == "Pending Approval",
                )
            ).all():
                act.status = "Superseded"
                notes = list(act.notes or [])
                notes.append(
                    {
                        "ts_utc": ensure_utc(now_utc).isoformat(),
                        "role": "Verification Orchestrator",
                        "text": "Superseded during recovery verification after staffing coverage met thresholds; restricted cover was not executed.",
                    }
                )
                act.notes = notes
            for p_appr in db.scalars(
                select(ApprovalRecord).where(
                    ApprovalRecord.case_id == case.id,
                    ApprovalRecord.status == "Pending",
                    ApprovalRecord.restricted_action_type.in_(["overtime", "reassignment", "schedule_change", "vendor_dispatch"]),
                )
            ).all():
                p_appr.status = "Superseded"
                p_appr.decided_by_role = "Verification Orchestrator"
                p_appr.decided_by_name = actor.actor_name
                p_appr.decision_comment = "Superseded after verified staffing recovery; restricted action never approved or dispatched."
                p_appr.decided_at_utc = ensure_utc(now_utc)

    pending_approvals = db.scalars(
        select(ApprovalRecord).where(ApprovalRecord.case_id == case.id, ApprovalRecord.status == "Pending")
    ).all()
    unfinished_actions = db.scalars(
        select(WorkAction).where(
            WorkAction.case_id == case.id,
            WorkAction.status.in_(["Pending Approval", "Assigned", "In Progress"]),
            # Advisory follow-up rechecks are resolved by verification itself once production recovers
            (WorkAction.requires_approval.is_(True)) | (WorkAction.action_kind != "prod_restart_check"),
        )
    ).all()
    actions_ok = len(pending_approvals) == 0 and len(unfinished_actions) == 0
    if not actions_ok:
        db.add(
            VerificationRecord(
                id=str(uuid.uuid4()),
                case_id=case.id,
                attempt=att,
                domain="coordinator",
                check_category="action_execution",
                status="Failed",
                checks=[
                    {
                        "name": "Human approvals & assigned actions completed",
                        "ok": False,
                        "detail": f"{len(pending_approvals)} pending approval(s), {len(unfinished_actions)} incomplete work action(s)",
                    }
                ],
                explanation="Operational case cannot close while restricted approvals or required operational work actions remain pending/incomplete.",
                verified_at_utc=ensure_utc(now_utc),
            )
        )

    live_recovery_passed = not live
    live_relapse = False
    if live:
        energy_evidence_ok = True
        if case.primary_domain == "energy":
            energy_rows = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all()
            energy_evidence_ok = bool(energy_rows) and all(row.quality_passed for row in energy_rows)
        can_start = ut_ok and prod_ok and ehs_ok and wf_ok and actions_ok and energy_evidence_ok
        evidence_checks = [
            {"name": "Equipment", "ok": ut_ok}, {"name": "Production", "ok": prod_ok},
            {"name": "Workforce", "ok": wf_ok}, {"name": "EHS", "ok": ehs_ok},
            {"name": "Required actions", "ok": actions_ok},
            {"name": "Energy measurement basis", "ok": energy_evidence_ok},
        ]
        if window and case.last_event_at_utc and ensure_utc(case.last_event_at_utc) > window.started_at_utc:
            window.status = "superseded"
            window.ended_at_utc = now_utc
            window.last_checked_at_utc = now_utc
            window.checks = [{"name": "New linked evidence", "ok": False, "reason": "reassessment_required"}]
            db.flush()
            window = None
        if window is None and can_start:
            hold = get_num_config(tmap, "recovery_hold_seconds", 0)
            max_gap = int(get_num_config(tmap, "recovery_max_observation_gap_seconds", 0))
            if max_gap >= hold:
                raise MissingPlantConfiguration(case.plant_id, "recovery_max_observation_gap_seconds")
            window = RecoveryVerificationWindow(
                id=str(uuid.uuid4()), plant_id=case.plant_id, case_id=case.id, status="observing",
                started_at_utc=now_utc, target_at_utc=now_utc + timedelta(seconds=hold),
                last_checked_at_utc=now_utc, max_gap_seconds=max_gap, checks=evidence_checks,
            )
            db.add(window)
            window_job_key = f"recovery-window:{window.id}"
            if not db.scalar(select(ScheduledJob.id).where(ScheduledJob.plant_id == case.plant_id, ScheduledJob.dedupe_key == window_job_key)):
                db.add(ScheduledJob(
                    id=str(uuid.uuid4()), plant_id=case.plant_id, case_id=case.id,
                    work_action_id=None, job_type="recovery_window_check", dedupe_key=window_job_key,
                    status="queued", run_at_utc=window.target_at_utc,
                    payload={"verification_window_id": window.id}, attempts=0, max_attempts=5,
                    created_at_utc=ensure_utc(now_utc),
                ))
        elif window is not None:
            history = assess_recovery_history(db, case, window, end=now_utc)
            window.last_checked_at_utc = now_utc
            window.checks = [*evidence_checks, *history]
            live_relapse = any(check.get("reason") == "relapse" for check in history) and actions_ok
            if live_relapse:
                window.status = "relapsed"
                window.ended_at_utc = now_utc
            elif now_utc >= ensure_utc(window.target_at_utc):
                live_recovery_passed = can_start and all(check["ok"] for check in history)
                window.status = "passed" if live_recovery_passed else "blocked"
                window.ended_at_utc = now_utc
        if not live_recovery_passed and not live_relapse:
            observing = window is not None and window.status == "observing"
            desired = "Verifying" if observing else "Pending Verification"
            if case.status != desired:
                append_case_event(
                    db, case, event_kind="recovery_window_observing" if observing else "recovery_window_blocked",
                    to_status=desired, actor_role="Verification Orchestrator", actor_name=actor.actor_name,
                    summary="Recovery evidence must pass the live hold window before closure.",
                    details={"window_id": window.id if window else None, "checks": evidence_checks}, at_utc=now_utc,
                )
            db.commit()
            return {"status": case.status, "verification_window_id": window.id if window else None,
                    "checks": window.checks if window else evidence_checks}
        if live_relapse:
            # Re-enter the established failure flow once for the completed window.
            ut_ok = False
            ut_stale_blocked = False
            ut_expl = "A fresh observation recorded a relapse in the live recovery window."

    if ut_ok and prod_ok and ehs_ok and wf_ok and actions_ok and live_recovery_passed:
        if live:
            alarms = db.scalars(select(Alarm).where(
                Alarm.plant_id == case.plant_id, Alarm.case_id == case.id, Alarm.state == "Active",
            )).all()
            for alarm in alarms:
                alarm.state = "Cleared"
                alarm.cleared_at_utc = now_utc
        for recheck_act in db.scalars(
            select(WorkAction).where(
                WorkAction.case_id == case.id,
                WorkAction.action_kind == "prod_restart_check",
                WorkAction.status.in_(["Assigned", "In Progress"]),
            )
        ).all():
            recheck_act.status = "Completed"
            recheck_act.completed_at_utc = ensure_utc(now_utc)
            notes = list(recheck_act.notes or [])
            notes.append({"ts_utc": ensure_utc(now_utc).isoformat(), "role": actor.role, "text": "Resolved automatically by passing production recovery verification."})
            recheck_act.notes = notes
        case.closed_at_utc = ensure_utc(now_utc)
        case.next_investigation = None
        append_case_event(
            db,
            case,
            event_kind="verified_and_closed",
            to_status="Closed",
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary="Equipment, production, and staffing recovery verified. Operational case closed (Energy M&V tracked separately).",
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
        recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
        record_agent_run(
            db,
            plant_id=case.plant_id,
            agent_name="VerificationOrchestrator",
            trigger_kind="recovery_verification",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="succeeded",
            parent_run_id=parent_run_id,
            source_event_id=source_event_id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            recommendation_ids=[r["id"] for r in (case.recommendations or []) if r.get("id")],
            summary=f"Verification attempt #{att} passed all domain checks; {case.case_code} closed.",
        )
        live_bus.emit_durable(
            db,
            event_type="case_closed",
            data={"plant_id": case.plant_id, "case_id": case.id, "case_code": case.case_code},
            plant_id=case.plant_id,
            case_id=case.id,
        )
        db.commit()
        return {"status": "Closed", "equipment_recovered": True, "production_recovered": True, "workforce_recovered": wf_ok, "next_investigation": None}

    if ut_ok and prod_ok and ehs_ok and wf_ok and not actions_ok:
        msg = "Equipment, production, and staffing checks passed, but case cannot close until pending human approvals and required operational actions are completed."
        append_case_event(
            db,
            case,
            event_kind="verification_blocked_pending_actions",
            to_status=None,
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary=msg,
            at_utc=now_utc,
        )
        recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
        record_agent_run(
            db,
            plant_id=case.plant_id,
            agent_name="VerificationOrchestrator",
            trigger_kind="recovery_verification",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            parent_run_id=parent_run_id,
            source_event_id=source_event_id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            failure_category="pending_approvals_or_actions",
            retry_or_fallback_outcome="closure_blocked_pending_actions",
            summary=f"Verification attempt #{att} blocked closure on {case.case_code}: pending approvals or work actions.",
        )
        db.commit()
        return {
            "status": case.status,
            "equipment_recovered": True,
            "production_recovered": True,
            "workforce_recovered": True,
            "actions_completed": False,
            "next_investigation": msg,
        }

    if is_wf_scope and ut_ok and prod_ok and ehs_ok and not wf_ok:
        case.verification_failures += 1
        case.next_investigation = wf_expl
        append_case_event(
            db,
            case,
            event_kind="verification_failed",
            to_status="Verification Failed",
            actor_role="Verification Orchestrator",
            actor_name=actor.actor_name,
            summary=f"Workforce coverage verification failed: {wf_expl}",
            at_utc=now_utc,
        )
        recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
        record_agent_run(
            db,
            plant_id=case.plant_id,
            agent_name="VerificationOrchestrator",
            trigger_kind="recovery_verification",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            parent_run_id=parent_run_id,
            source_event_id=source_event_id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            failure_category="workforce_coverage_unmet",
            retry_or_fallback_outcome="kept_open_for_staffing",
            summary=f"Verification attempt #{att} failed staffing threshold on {case.case_code}.",
        )
        db.commit()
        return {
            "status": case.status,
            "equipment_recovered": True,
            "production_recovered": True,
            "workforce_recovered": False,
            "next_investigation": wf_expl,
        }

    if ut_ok and not prod_ok:
        execute_allowed_digital_tool(
            db,
            tool_name="schedule_recheck",
            plant_id=case.plant_id,
            case=case,
            actor=actor,
            now_utc=now_utc,
            params={
                "domain": "utilities",
                "action_kind": "prod_restart_check",
                "title": f"Investigate stopped lines ({', '.join(case.affected_lines or [])}) after air recovery",
                "description": next_inv or "Inspect feeder power panels, machine interlock resets, and line readiness.",
                "line_id": case.affected_lines[0] if case.affected_lines else None,
                "owner_role": "Production Line Supervisor",
                "expected_benefit": "Confirms downstream line restart and restores scheduled throughput",
            },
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
        recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
        record_agent_run(
            db,
            plant_id=case.plant_id,
            agent_name="VerificationOrchestrator",
            trigger_kind="recovery_verification",
            started_at_utc=run_started_utc,
            ended_at_utc=utcnow(),
            status="partial",
            parent_run_id=parent_run_id,
            source_event_id=source_event_id,
            case_id=case.id,
            decision_mode="deterministic",
            model_used=False,
            permitted_tools_used=["schedule_recheck"],
            failure_category="production_not_recovered",
            retry_or_fallback_outcome="routed_downstream_recheck",
            summary=f"Equipment recovered on {case.case_code}, production remained stopped; scheduled downstream recheck.",
        )
        live_bus.emit_durable(
            db,
            event_type="partial_recovery",
            data={"plant_id": case.plant_id, "case_id": case.id, "next_investigation": next_inv},
            plant_id=case.plant_id,
            case_id=case.id,
        )
        db.commit()
        return {
            "status": case.status,
            "equipment_recovered": True,
            "production_recovered": False,
            "next_investigation": next_inv,
        }

    case.verification_failures += 1
    if case.verification_failures <= max_retries and not ut_stale_blocked:
        case.approval_level = min(2, case.approval_level + 1)
        case.escalated = True
        last_act = db.scalar(
            select(WorkAction)
            .where(WorkAction.case_id == case.id, WorkAction.action_kind == "ut_restore")
            .order_by(desc(WorkAction.created_at_utc))
        )
        # Only create a retry action if no open retry already exists
        open_retry = db.scalar(
            select(WorkAction).where(
                WorkAction.case_id == case.id,
                WorkAction.status.in_(["Assigned", "In Progress"]),
                WorkAction.retry_count >= case.verification_failures,
            )
        )
        if last_act and not open_retry:
            if last_act.status != "Superseded":
                last_act.status = "Superseded"
            retry = WorkAction(
                    id=str(uuid.uuid4()),
                    action_code=_next_action_code(db),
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
                    requested_by_issuer=last_act.requested_by_issuer,
                    requested_by_subject=last_act.requested_by_subject,
                    assigned_executor_issuer=last_act.assigned_executor_issuer,
                    assigned_executor_subject=last_act.assigned_executor_subject,
                    requires_approval=last_act.requires_approval,
                    restricted_action_type=last_act.restricted_action_type,
                    status="Pending Approval" if last_act.requires_approval else "Assigned",
                    retry_count=last_act.retry_count + 1,
                    required_skill_code=last_act.required_skill_code,
                    requires_loto=last_act.requires_loto,
                    created_at_utc=ensure_utc(now_utc),
                )
            db.add(retry)
            if retry.requires_approval:
                req_restricted_type = retry.restricted_action_type or ""
                policy = get_action_policy(db, case.plant_id, req_restricted_type)
                if not policy or policy.tier < 2 or not policy.approver_roles:
                    raise ValueError("Retry blocked: current restricted-action approval policy is missing or incomplete.")
                db.flush()
                prior_plan = db.scalar(select(func.max(ApprovalRecord.plan_version)).where(ApprovalRecord.case_id == case.id)) or 0
                _create_approval_once(
                    db,
                    case_id=case.id,
                    plan_version=int(prior_plan) + 1,
                    level=case.approval_level,
                    action_scope=f"Retry #{case.verification_failures}: {retry.title}",
                    restricted_action_type=req_restricted_type,
                    required_roles=list(policy.approver_roles),
                    due_utc=ensure_utc(now_utc) + timedelta(seconds=int(get_num_config(tmap, "sla_supervisor_approval", 600.0))),
                    now_utc=ensure_utc(now_utc),
                    action_id=retry.id,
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
                else f"Verification retries exhausted ({case.verification_failures}); escalated to Plant Manager hold."
            ),
            at_utc=now_utc,
        )

    recalculate_case_impact_ledger(db, case=case, now_utc=now_utc)
    if (case.business_impact or {}).get("recovery_option_plan"):
        _rank_and_persist_case_recovery_plan(db, case=case, now_utc=now_utc)
    record_agent_run(
        db,
        plant_id=case.plant_id,
        agent_name="VerificationOrchestrator",
        trigger_kind="recovery_verification",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="partial",
        parent_run_id=parent_run_id,
        source_event_id=source_event_id,
        case_id=case.id,
        decision_mode="deterministic",
        model_used=False,
        failure_category="stale_telemetry_blocked" if ut_stale_blocked else "equipment_verification_failed",
        retry_count=case.verification_failures,
        retry_or_fallback_outcome="blocked_stale_data" if ut_stale_blocked else ("plant_head_hold" if case.plant_head_hold else "retry_action_created"),
        summary=f"Verification attempt #{att} blocked/failed on {case.case_code} (stale_blocked={ut_stale_blocked}).",
    )
    live_bus.emit_durable(
        db,
        event_type="verification_failed",
        data={"plant_id": case.plant_id, "case_id": case.id, "stale_blocked": ut_stale_blocked},
        plant_id=case.plant_id,
        case_id=case.id,
    )
    db.commit()
    return {
        "status": case.status,
        "equipment_recovered": ut_ok,
        "production_recovered": prod_ok,
        "stale_blocked": ut_stale_blocked,
        "next_investigation": case.next_investigation,
    }


def compute_plant_value_summary(db: Session, plant_id: str = "PL-01") -> dict[str, Any]:
    """Aggregate plant-level operational and business value metrics, separating estimates from verified M&V."""
    plant = get_plant(db, plant_id)
    now_utc = utcnow()
    all_cases = db.scalars(select(IncidentCase).where(IncidentCase.plant_id == plant_id)).all()
    cases = [case for case in all_cases if case.is_synthetic == plant.is_synthetic]
    case_provenance = {
        "synthetic": sum(bool(case.is_synthetic) for case in all_cases),
        "live": sum(not bool(case.is_synthetic) for case in all_cases),
    }
    source_event_provenance = {"synthetic": 0, "live": 0}
    for is_synthetic, count in db.execute(
        select(SourceEvent.is_synthetic, func.count()).where(SourceEvent.plant_id == plant_id).group_by(SourceEvent.is_synthetic)
    ).all():
        source_event_provenance["synthetic" if is_synthetic else "live"] = int(count)
    open_cases = [c for c in cases if c.status != "Closed"]
    closed_cases = [c for c in cases if c.status == "Closed" and c.closed_at_utc]

    ack_times = [
        (ensure_utc(c.ack_at_utc) - ensure_utc(c.opened_at_utc)).total_seconds()
        for c in cases
        if c.ack_at_utc
    ]
    mtta_s = round(sum(ack_times) / len(ack_times), 1) if ack_times else None

    res_times = [
        (ensure_utc(c.closed_at_utc) - ensure_utc(c.opened_at_utc)).total_seconds()
        for c in closed_cases
        if c.closed_at_utc
    ]
    mttr_s = round(sum(res_times) / len(res_times), 1) if res_times else None

    def case_metric(records, key, digits):
        values = [case.business_impact[key] for case in records
                  if (case.business_impact or {}).get(key) is not None]
        return round(sum(float(value) for value in values), digits) if values else None

    open_exposure = case_metric(open_cases, "estimated_total_exposure", 0)
    open_output_loss_uph = case_metric(open_cases, "output_loss_uph", 1)
    est_downtime_min = case_metric(cases, "estimated_downtime_min", 1)

    case_ids = [c.id for c in cases]
    actions = db.scalars(select(WorkAction).where(WorkAction.case_id.in_(case_ids))).all() if case_ids else []
    completed_acts = sum(1 for a in actions if a.status == "Completed")
    action_completion_pct = round((completed_acts / len(actions)) * 100.0, 1) if actions else None

    verifs = db.scalars(select(VerificationRecord).where(VerificationRecord.case_id.in_(case_ids))).all() if case_ids else []
    passed_verifs = sum(1 for v in verifs if v.status == "Passed")
    verif_pass_pct = round((passed_verifs / len(verifs)) * 100.0, 1) if verifs else None

    mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id.in_(case_ids))).all() if case_ids else []
    verified_energy = [mv.measured_savings_kwh for mv in mvs
                       if mv.status == "Verified" and mv.measured_savings_kwh is not None]
    verified_costs = [mv.measured_savings for mv in mvs
                      if mv.status == "Verified" and mv.measured_savings is not None]
    pending_energy = [mv.est_kwh for mv in mvs if mv.status == "Pending" and mv.est_kwh is not None]
    pending_costs = [mv.est_cost for mv in mvs if mv.status == "Pending" and mv.est_cost is not None]
    estimated_pending_kwh = sum(pending_energy) if pending_energy else None
    estimated_pending_cost = sum(pending_costs) if pending_costs else None
    rejected_mv_count = sum(1 for m in mvs if m.status == "Rejected")
    verified_mv_count = sum(1 for m in mvs if m.status == "Verified")
    pending_mv_count = sum(1 for m in mvs if m.status == "Pending")
    evidence_count = len(db.scalars(select(EvidenceRef.id).where(EvidenceRef.case_id.in_(case_ids))).all()) if case_ids else 0

    lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id, ProductionLine.is_synthetic == plant.is_synthetic)).all()
    total_kw = sum(float(line.current_kw) for line in lines if line.current_kw is not None) if lines and all(line.current_kw is not None for line in lines) else None
    total_uph = sum(line.units_per_hour_actual for line in lines)
    sec_now = round(total_kw / total_uph, 3) if total_kw is not None and total_uph > 0 else None
    local_hour = now_utc.astimezone(ZoneInfo(plant.timezone)).hour
    try:
        tariff_name, rate = current_tariff_rate(db, local_hour, plant_id)
    except MissingPlantConfiguration:
        tariff_name, rate = None, None
    cost_per_unit = round(sec_now * rate, 2) if sec_now is not None and rate is not None else None

    # Backfill missing ledger entries (or legacy pre-timestamps/obsolete-EHS entries) idempotently, then aggregate via SQL
    existing_ledger_cases = set(
        db.scalars(select(CaseImpactEntry.case_id).where(CaseImpactEntry.plant_id == plant_id, CaseImpactEntry.is_synthetic == plant.is_synthetic).distinct()).all()
    )
    stale_legacy_cases = set(
        db.scalars(
            select(CaseImpactEntry.case_id)
            .where(
                CaseImpactEntry.plant_id == plant_id,
                (CaseImpactEntry.measure_key == "ehs_hazard_exposure")
                | (CaseImpactEntry.source_timestamps == text("'{}'::jsonb")),
            )
            .distinct()
        ).all()
    )
    needs_sync = [c for c in cases if (c.id not in existing_ledger_cases or c.id in stale_legacy_cases)]
    if needs_sync:
        for mc in needs_sync:
            recalculate_case_impact_ledger(db, case=mc)
        db.commit()

    family_expr = sa_case(
        (CaseImpactEntry.measure_key.like("energy_mv:%"), "energy_mv_savings"),
        else_=CaseImpactEntry.measure_key,
    )
    agg_rows = db.execute(
        select(
            family_expr.label("measure_family"),
            CaseImpactEntry.unit.label("unit"),
            CaseImpactEntry.value_stage.label("value_stage"),
            func.count(CaseImpactEntry.id).label("cnt"),
            func.coalesce(
                func.sum(sa_case((CaseImpactEntry.value_num.is_not(None), CaseImpactEntry.value_num), else_=0.0)),
                0.0,
            ).label("val_sum"),
            func.coalesce(
                func.sum(
                    sa_case(
                        (
                            and_(
                                CaseImpactEntry.financial_value.is_not(None),
                                CaseImpactEntry.currency_code == plant.currency_code,
                            ),
                            CaseImpactEntry.financial_value,
                        ),
                        else_=0.0,
                    )
                ),
                0.0,
            ).label("fin_sum"),
            func.coalesce(func.sum(sa_case((CaseImpactEntry.financial_value.is_(None), 1), else_=0)), 0).label("no_cost_cnt"),
        )
        .where(CaseImpactEntry.plant_id == plant_id, CaseImpactEntry.is_synthetic == plant.is_synthetic)
        .group_by(family_expr, CaseImpactEntry.unit, CaseImpactEntry.value_stage)
    ).all()

    counts_by_stage = {s: 0 for s in ("estimated", "measured", "verified", "unavailable")}
    no_cost_total = 0
    phys_index: dict[tuple[str, str], dict[str, Any]] = {}
    fin_index: dict[str, dict[str, float]] = {}

    for r in agg_rows:
        stg = r.value_stage
        cnt = int(r.cnt or 0)
        if stg in counts_by_stage:
            counts_by_stage[stg] += cnt
        no_cost_total += int(r.no_cost_cnt or 0)

        p_bucket = phys_index.setdefault(
            (r.measure_family, r.unit),
            {"unit": r.unit, "estimated": 0.0, "measured": 0.0, "verified": 0.0, "unavailable_count": 0},
        )
        if stg == "unavailable":
            p_bucket["unavailable_count"] += cnt
        elif stg in ("estimated", "measured", "verified"):
            p_bucket[stg] = round(p_bucket[stg] + float(r.val_sum or 0.0), 2)

        if stg in ("estimated", "measured", "verified"):
            f_bucket = fin_index.setdefault(
                r.measure_family,
                {"estimated": 0.0, "measured": 0.0, "verified": 0.0},
            )
            f_bucket[stg] = round(f_bucket[stg] + float(r.fin_sum or 0.0), 2)

    def _stage_vals(family: str, unit: str) -> dict[str, Any]:
        return phys_index.get(
            (family, unit),
            {"unit": unit, "estimated": 0.0, "measured": 0.0, "verified": 0.0, "unavailable_count": 0},
        )

    def _fin_vals(family: str) -> dict[str, float]:
        return fin_index.get(family, {"estimated": 0.0, "measured": 0.0, "verified": 0.0})

    prod_fin = _fin_vals("contribution_margin_loss")
    wf_fin = _fin_vals("staffing_mitigation_cost")
    idle_fin = _fin_vals("energy_idle_waste")
    mv_fin = _fin_vals("energy_mv_savings")

    ledger_summary = {
        "distinct_cases_covered": len(
            set(db.scalars(select(CaseImpactEntry.case_id).where(CaseImpactEntry.plant_id == plant_id, CaseImpactEntry.is_synthetic == plant.is_synthetic).distinct()).all())
        ),
        "counts_by_stage": counts_by_stage,
        "physical_measures_by_unit_and_stage": {
            "downtime_duration": _stage_vals("downtime_duration", "minutes"),
            "affected_production_units": _stage_vals("affected_production_units", "units"),
            "staffing_coverage_gap": _stage_vals("staffing_coverage_gap", "headcount"),
            "energy_idle_waste": _stage_vals("energy_idle_waste", "kWh"),
            "energy_mv_savings": _stage_vals("energy_mv_savings", "kWh"),
            "ehs_incidents_reported": _stage_vals("ehs_incidents_reported", "incidents"),
            "ehs_hazard_clearance": _stage_vals("ehs_hazard_clearance", "clearances"),
        },
        "financial_by_direction_and_stage": {
            "currency_code": plant.currency_code,
            "exposure_and_cost": {
                "contribution_margin_loss": prod_fin,
                "workforce_mitigation_cost": wf_fin,
                "energy_idle_cost": idle_fin,
                "total_exposure_and_cost": {
                    s: round(prod_fin[s] + wf_fin[s] + idle_fin[s], 2)
                    for s in ("estimated", "measured", "verified")
                },
            },
            "savings": {
                "energy_mv_savings": mv_fin,
            },
            "entries_without_cost_basis": no_cost_total,
        },
    }

    return {
        "plant_id": plant_id,
        "currency_code": plant.currency_code,
        "currency_symbol": plant.currency_symbol,
        "unit_system": plant.unit_system,
        "timezone": plant.timezone,
        "open_risk_exposure": open_exposure,
        "open_output_loss_uph": open_output_loss_uph,
        "mtta_seconds": mtta_s,
        "mttr_seconds": mttr_s,
        "cumulative_est_downtime_min": est_downtime_min,
        "factory_sec_kwh_per_unit": sec_now,
        "energy_cost_per_unit": cost_per_unit,
        "action_completion_pct": action_completion_pct,
        "verification_pass_pct": verif_pass_pct,
        "verified_savings_kwh": round(sum(verified_energy), 1) if verified_energy else None,
        "verified_savings_cost": round(sum(verified_costs), 0) if verified_costs else None,
        "estimated_pending_kwh": round(estimated_pending_kwh, 1) if estimated_pending_kwh is not None else None,
        "estimated_pending_cost": round(estimated_pending_cost, 0) if estimated_pending_cost is not None else None,
        "impact_ledger": ledger_summary,
        "provenance": {
            "cases_by_source": case_provenance,
            "source_events_by_source": source_event_provenance,
            "total_cases": len(cases),
            "open_cases": len(open_cases),
            "closed_cases": len(closed_cases),
            "evidence_refs_linked": evidence_count,
            "mv_counts": {
                "verified": verified_mv_count,
                "pending": pending_mv_count,
                "rejected": rejected_mv_count,
            },
            "tariff_basis": {"tariff_name": tariff_name, "rate_per_kwh": rate, "currency": plant.currency_code},
            "formulas": {
                "open_risk_exposure": "Sum of business_impact.estimated_total_exposure across non-closed cases",
                "factory_sec_kwh_per_unit": "Sum(line.current_kw) / Sum(line.units_per_hour_actual) across plant lines",
                "energy_cost_per_unit": "factory_sec_kwh_per_unit * active tariff rate",
                "verified_savings": "Sum of EnergyBaselineMv.measured_savings_* where status == 'Verified' only",
                "impact_ledger": "SQL sum over unique (plant_id, case_id, measure_key) rows grouped by value_stage (estimated, measured, verified, unavailable); omits financial claims where cost_basis is unavailable",
            },
            "roi_claimed": False,
        },
        "is_synthetic": plant.is_synthetic,
        "disclaimer": "Operational metrics are advisory. Verified savings include M&V-passed records only; estimates are shown separately and no unverified ROI is claimed.",
    }


def generate_shift_handover(
    db: Session,
    *,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    parent_run_id: str | None = None,
) -> ShiftHandover:
    run_started_utc = utcnow()
    try:
        return _generate_shift_handover_core(
            db,
            actor=actor,
            now_utc=now_utc,
            plant_id=plant_id,
            parent_run_id=parent_run_id,
            run_started_utc=run_started_utc,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="ShiftHandoverAgent",
            trigger_kind="shift_handover",
            started_at_utc=run_started_utc,
            parent_run_id=parent_run_id,
            exc=exc,
            summary=f"Shift handover generation failed ({type(exc).__name__}).",
        )
        raise


def _generate_shift_handover_core(
    db: Session,
    *,
    actor: ActorContext,
    now_utc: datetime,
    plant_id: str = "PL-01",
    parent_run_id: str | None = None,
    run_started_utc: datetime | None = None,
) -> ShiftHandover:
    run_started_utc = run_started_utc or utcnow()
    plant = get_plant(db, plant_id)
    cur_sh = current_shift_for_time(db, now_utc, plant_id)
    plant_shifts = db.scalars(select(Shift).where(Shift.plant_id == plant_id).order_by(Shift.start_hour)).all()
    if plant_shifts:
        shift_ids = [s.id for s in plant_shifts]
        idx = shift_ids.index(cur_sh) if cur_sh in shift_ids else 0
        next_sh = shift_ids[(idx + 1) % len(shift_ids)]
    else:
        next_sh = {"SH-A": "SH-B", "SH-B": "SH-C", "SH-C": "SH-A"}.get(cur_sh, "SH-B")

    open_cases = db.scalars(
        select(IncidentCase)
        .where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.is_synthetic.is_(plant.is_synthetic),
            IncidentCase.status != "Closed",
        )
        .order_by(desc(IncidentCase.priority_score))
    ).all()
    pending_mvs = db.scalars(select(EnergyBaselineMv).join(IncidentCase).where(
        IncidentCase.plant_id == plant_id,
        IncidentCase.is_synthetic.is_(plant.is_synthetic),
        EnergyBaselineMv.status != "Verified",
    )).all()
    open_ehs = db.scalars(
        select(EhsIncident).where(
            EhsIncident.plant_id == plant_id,
            EhsIncident.is_synthetic.is_(plant.is_synthetic),
            EhsIncident.hazard_cleared.is_(False),
        )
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
            "est_cost": m.est_cost,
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
        f"Shift Handover {cur_sh} -> {next_sh} ({plant.short_name}, Readiness {score}%): "
        f"{len(open_cases)} unresolved case(s), {len(pending_mvs)} pending/rejected M&V item(s), "
        f"{len(open_ehs)} open EHS CAPA item(s). "
        + (f"Top priority: {unresolved_payload[0]['case_code']} ({unresolved_payload[0]['next_action']})." if unresolved_payload else "No open incidents.")
    )
    nar = llm_gateway.generate_advisory_text(
        plant_id=plant_id,
        case_id=None,
        is_synthetic=plant.is_synthetic,
        purpose="Shift handover draft",
        system_prompt="Draft a concise shift handover from the provided structured facts. Respect the supplied data provenance.",
        evidence_context={
            "plant_id": plant_id,
            "is_synthetic": plant.is_synthetic,
            "from_shift": cur_sh,
            "to_shift": next_sh,
            "readiness_score": score,
            "unresolved_cases": unresolved_payload[:5],
            "pending_mv": mv_payload[:5],
            "open_ehs": ehs_payload[:5],
        },
        fallback_text=fallback_summary,
    )

    ho = ShiftHandover(
        id=str(uuid.uuid4()),
        handover_code=next_prefixed_code(db, "HO-"),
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
    has_model_error = bool(nar.fallback_used and nar.failure_category and nar.failure_category != "domo_not_configured")
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="ShiftHandoverAgent",
        trigger_kind="shift_handover",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="partial" if has_model_error else "succeeded",
        parent_run_id=parent_run_id,
        decision_mode="hybrid_deterministic_plus_model" if nar.source == "domo_ai" else "deterministic",
        model_used=(nar.source == "domo_ai"),
        model_provider=nar.model_provider,
        model_id=nar.model_id,
        model_version=nar.model_version,
        evidence_ids=[str(c["case_code"]) for c in unresolved_payload[:5] if c.get("case_code")],
        failure_category=nar.failure_category if has_model_error else None,
        retry_count=max(0, nar.attempts - 1),
        retry_or_fallback_outcome="deterministic_fallback_used" if nar.fallback_used else "model_succeeded",
        summary=f"Generated {ho.handover_code} ({cur_sh} -> {next_sh}), readiness {score}% via {nar.source}.",
    )
    live_bus.emit_durable(
        db,
        event_type="handover_generated",
        data={"plant_id": plant_id, "handover_code": ho.handover_code, "readiness": score},
        plant_id=plant_id,
    )
    db.commit()
    return ho
