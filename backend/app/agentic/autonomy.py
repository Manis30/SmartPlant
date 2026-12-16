"""Controlled autonomy engine: shadow logging, track record, promotion gates, demotion, and kill switch."""
from __future__ import annotations

import hashlib
import uuid
from typing import Any

from sqlalchemy import desc, or_, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_edit_config
from app.core.time_utils import utcnow
from app.models import (
    ActionTrackRecord,
    AuditEvent,
    AutonomyKillSwitch,
    EhsIncident,
    Plant,
    PlantActionPolicy,
    ShadowDecision,
)
from app.services.config_service import get_action_policy, get_threshold_map

AUTONOMY_MODES = frozenset({"shadow", "supervised", "auto"})
PROHIBITED_ACTION_KINDS = frozenset({
    "plc_write", "scada_control", "scada_write", "interlock_override", "fire_system_change",
})
DEFAULT_PROMOTION_CRITERIA = {
    "min_shadow_decisions": 5,
    "min_acceptance_rate": 0.85,
    "min_verified_success_rate": 0.90,
    "max_safety_violations": 0,
}


def is_execution_halted(
    db: Session,
    *,
    plant_id: str,
    domain: str,
    action_kind: str,
) -> tuple[bool, str | None]:
    """Return (halted, reason) if any active kill switch covers this plant, domain, or action kind."""
    if action_kind in PROHIBITED_ACTION_KINDS:
        return True, "prohibited_control_or_safety_action"
    switches = db.scalars(
        select(AutonomyKillSwitch).where(
            AutonomyKillSwitch.plant_id == plant_id,
            AutonomyKillSwitch.halted.is_(True),
            or_(
                (AutonomyKillSwitch.scope_type == "plant") & (AutonomyKillSwitch.scope_value == "*"),
                (AutonomyKillSwitch.scope_type == "domain") & (AutonomyKillSwitch.scope_value == domain),
                (AutonomyKillSwitch.scope_type == "action_kind") & (AutonomyKillSwitch.scope_value == action_kind),
            ),
        )
    ).all()
    if switches:
        first = switches[0]
        return True, f"kill_switch:{first.scope_type}={first.scope_value}:{first.reason}"
    return False, None


def set_kill_switch(
    db: Session,
    *,
    plant_id: str,
    scope_type: str,
    scope_value: str,
    halted: bool,
    reason: str,
    actor: ActorContext,
) -> AutonomyKillSwitch:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    stype = scope_type.strip().lower()
    if stype not in {"plant", "domain", "action_kind"}:
        raise ValueError(f"Unsupported kill-switch scope_type '{scope_type}'.")
    sval = "*" if stype == "plant" else scope_value.strip()
    now = utcnow()
    rec = db.scalar(
        select(AutonomyKillSwitch).where(
            AutonomyKillSwitch.plant_id == plant_id,
            AutonomyKillSwitch.scope_type == stype,
            AutonomyKillSwitch.scope_value == sval,
        )
    )
    if rec is None:
        rec = AutonomyKillSwitch(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            scope_type=stype,
            scope_value=sval,
            halted=halted,
            reason=reason.strip(),
            updated_by_role=actor.role,
            updated_by_name=actor.actor_name,
            updated_at_utc=now,
        )
        db.add(rec)
    else:
        rec.halted = halted
        rec.reason = reason.strip()
        rec.updated_by_role = actor.role
        rec.updated_by_name = actor.actor_name
        rec.updated_at_utc = now
    db.flush()
    _audit_autonomy(
        db,
        plant_id=plant_id,
        actor=actor,
        kind="autonomy_kill_switch_updated",
        message=f"Kill switch {stype}={sval} set halted={halted}: {reason.strip()}",
        details={"scope_type": stype, "scope_value": sval, "halted": halted},
    )
    return rec


def record_shadow_decision(
    db: Session,
    *,
    plant_id: str,
    case_id: str,
    action_kind: str,
    domain: str,
    would_execute_payload: dict[str, Any],
    is_synthetic: bool,
) -> ShadowDecision:
    """Record a side-effect-free shadow recommendation before human review."""
    rec = ShadowDecision(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        case_id=case_id,
        action_kind=action_kind,
        domain=domain,
        would_execute_payload=dict(would_execute_payload),
        is_synthetic=is_synthetic,
        created_at_utc=utcnow(),
    )
    db.add(rec)
    db.flush()
    return rec


def resolve_shadow_decision(
    db: Session,
    *,
    plant_id: str,
    shadow_id: str,
    human_decision: str,
    matched_human: bool,
    verification_outcome: str | None = None,
    safety_violation: bool = False,
) -> ShadowDecision | None:
    rec = db.scalar(
        select(ShadowDecision).where(ShadowDecision.id == shadow_id, ShadowDecision.plant_id == plant_id)
    )
    if rec is None:
        return None
    rec.human_decision = human_decision
    rec.matched_human = matched_human
    rec.verification_outcome = verification_outcome
    rec.safety_violation = safety_violation
    rec.resolved_at_utc = utcnow()
    db.flush()
    return rec


def record_action_track_event(
    db: Session,
    *,
    plant_id: str,
    agent_name: str,
    action_kind: str,
    event: str,
) -> ActionTrackRecord:
    """Increment rolling track-record metrics ('proposal'|'approval'|'rejection'|'execution'|'verified_success'|'verified_failure'|'safety_violation')."""
    now = utcnow()
    rec = db.scalar(
        select(ActionTrackRecord).where(
            ActionTrackRecord.plant_id == plant_id,
            ActionTrackRecord.agent_name == agent_name,
            ActionTrackRecord.action_kind == action_kind,
        )
    )
    if rec is None:
        rec = ActionTrackRecord(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            agent_name=agent_name,
            action_kind=action_kind,
            proposals_count=0,
            approvals_count=0,
            rejections_count=0,
            executions_count=0,
            verified_successes_count=0,
            verified_failures_count=0,
            safety_violations_count=0,
            updated_at_utc=now,
        )
        db.add(rec)

    field_map = {
        "proposal": "proposals_count",
        "approval": "approvals_count",
        "rejection": "rejections_count",
        "execution": "executions_count",
        "verified_success": "verified_successes_count",
        "verified_failure": "verified_failures_count",
        "safety_violation": "safety_violations_count",
    }
    if event not in field_map:
        raise ValueError(f"Unsupported track-record event '{event}'.")
    attr = field_map[event]
    setattr(rec, attr, int(getattr(rec, attr)) + 1)
    rec.last_event_at_utc = now
    rec.updated_at_utc = now
    db.flush()
    return rec


def evaluate_promotion_eligibility(
    db: Session,
    *,
    plant_id: str,
    action_kind: str,
) -> dict[str, Any]:
    """Check whether an action kind meets reviewed policy thresholds & live operational history for admin promotion."""
    if action_kind in PROHIBITED_ACTION_KINDS:
        return {"eligible": False, "reasons": ["prohibited_action_kind"]}

    plant = db.get(Plant, plant_id)
    thresholds = get_threshold_map(db, plant_id)
    min_shadow = int(thresholds["autonomy_min_shadow_decisions"].value_num) if "autonomy_min_shadow_decisions" in thresholds and thresholds["autonomy_min_shadow_decisions"].value_num is not None else int(DEFAULT_PROMOTION_CRITERIA["min_shadow_decisions"])
    min_accept = float(thresholds["autonomy_min_acceptance_rate"].value_num) if "autonomy_min_acceptance_rate" in thresholds and thresholds["autonomy_min_acceptance_rate"].value_num is not None else float(DEFAULT_PROMOTION_CRITERIA["min_acceptance_rate"])
    min_verified = float(thresholds["autonomy_min_verified_success_rate"].value_num) if "autonomy_min_verified_success_rate" in thresholds and thresholds["autonomy_min_verified_success_rate"].value_num is not None else float(DEFAULT_PROMOTION_CRITERIA["min_verified_success_rate"])
    max_viols = int(DEFAULT_PROMOTION_CRITERIA["max_safety_violations"])

    shadow_filters = [
        ShadowDecision.plant_id == plant_id,
        ShadowDecision.action_kind == action_kind,
        ShadowDecision.is_synthetic.is_(False),
    ]
    shadows = db.scalars(select(ShadowDecision).where(*shadow_filters)).all()
    tracks = db.scalars(
        select(ActionTrackRecord).where(
            ActionTrackRecord.plant_id == plant_id, ActionTrackRecord.action_kind == action_kind
        )
    ).all()

    resolved = [s for s in shadows if s.human_decision is not None]
    shadow_count = len(resolved)
    matched_count = sum(1 for s in resolved if s.matched_human is True)
    shadow_acc = (matched_count / shadow_count) if shadow_count else None

    approvals = sum(t.approvals_count for t in tracks)
    rejections = sum(t.rejections_count for t in tracks)
    ver_ok = sum(t.verified_successes_count for t in tracks)
    ver_fail = sum(t.verified_failures_count for t in tracks)
    safety_viols = sum(t.safety_violations_count for t in tracks) + sum(1 for s in shadows if s.safety_violation)

    decision_total = approvals + rejections
    approval_rate = (approvals / decision_total) if decision_total else shadow_acc
    ver_total = ver_ok + ver_fail
    ver_rate = (ver_ok / ver_total) if ver_total else None

    open_hazards = db.scalar(
        select(EhsIncident.id)
        .where(EhsIncident.plant_id == plant_id, EhsIncident.is_synthetic.is_(False), EhsIncident.hazard_cleared.is_(False))
        .limit(1)
    )

    reasons: list[str] = []
    if plant is None or plant.is_synthetic:
        reasons.append("synthetic_evaluation_insufficient_for_production_autonomy")
    if shadow_count < min_shadow:
        reasons.append(f"shadow_decisions={shadow_count} < {min_shadow}")
    if approval_rate is None or approval_rate < min_accept:
        reasons.append("acceptance_rate_below_threshold")
    if ver_rate is None or ver_rate < min_verified:
        reasons.append("verified_success_rate_below_threshold")
    if safety_viols > max_viols:
        reasons.append(f"safety_violations={safety_viols} > 0")
    if open_hazards is not None:
        reasons.append("unresolved_blocking_ehs_hazard")

    return {
        "action_kind": action_kind,
        "eligible": len(reasons) == 0,
        "requires_explicit_admin_action": True,
        "shadow_decisions": shadow_count,
        "acceptance_rate": round(approval_rate, 3) if approval_rate is not None else None,
        "verified_success_rate": round(ver_rate, 3) if ver_rate is not None else None,
        "safety_violations": safety_viols,
        "criteria_thresholds": {
            "min_shadow_decisions": min_shadow,
            "min_acceptance_rate": min_accept,
            "min_verified_success_rate": min_verified,
            "max_safety_violations": max_viols,
        },
        "reasons": reasons,
    }


def set_policy_autonomy_mode(
    db: Session,
    *,
    plant_id: str,
    action_kind: str,
    target_mode: str,
    reason: str,
    actor: ActorContext,
) -> PlantActionPolicy:
    """Explicit Plant Manager promotion or manual demotion of action autonomy mode (never auto-promotes)."""
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    mode = target_mode.strip().lower()
    if mode not in AUTONOMY_MODES:
        raise ValueError(f"Unsupported autonomy_mode '{target_mode}'.")
    if action_kind in PROHIBITED_ACTION_KINDS and mode != "shadow":
        raise ValueError("Prohibited actions can never leave shadow/prohibited posture.")

    current = get_action_policy(db, plant_id, action_kind)
    if current is None:
        raise ValueError(f"No current PlantActionPolicy found for '{action_kind}' in plant '{plant_id}'.")

    if mode == "auto" and current.autonomy_mode != "auto":
        elig = evaluate_promotion_eligibility(db, plant_id=plant_id, action_kind=action_kind)
        if not elig["eligible"]:
            raise ValueError(f"Promotion criteria not satisfied: {'; '.join(elig['reasons'])}")

    max_ver = db.scalar(
        select(PlantActionPolicy.version)
        .where(PlantActionPolicy.plant_id == plant_id, PlantActionPolicy.action_kind == action_kind)
        .order_by(desc(PlantActionPolicy.version))
        .limit(1)
    ) or current.version
    current.is_current = False
    next_policy = PlantActionPolicy(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        action_kind=action_kind,
        tier=current.tier,
        autonomy_mode=mode,
        approver_roles=list(current.approver_roles or []),
        executor_roles=list(current.executor_roles or []),
        undo_window_seconds=current.undo_window_seconds,
        version=int(max_ver) + 1,
        is_current=True,
        changed_by_role=actor.role,
        changed_by_name=actor.actor_name,
        change_reason=reason.strip(),
        created_at_utc=utcnow(),
    )
    db.add(next_policy)
    db.flush()
    _audit_autonomy(
        db,
        plant_id=plant_id,
        actor=actor,
        kind="autonomy_mode_updated",
        message=f"Autonomy mode for {action_kind} updated to '{mode}': {reason.strip()}",
        details={"action_kind": action_kind, "autonomy_mode": mode, "policy_version": next_policy.version},
    )
    return next_policy


def demote_on_failure_or_violation(
    db: Session,
    *,
    plant_id: str,
    action_kind: str,
    reason: str,
) -> PlantActionPolicy | None:
    """Automatically demote autonomy_mode from 'auto' back to 'supervised' on failed verification or policy breach."""
    current = get_action_policy(db, plant_id, action_kind)
    if current is None or current.autonomy_mode != "auto":
        return current
    system_actor = ActorContext(
        role="Plant Manager",
        actor_name="Autonomy Safety Demotion Guard",
        plant_id=plant_id,
        is_synthetic_role_switch=False,
    )
    current.is_current = False
    next_policy = PlantActionPolicy(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        action_kind=action_kind,
        tier=current.tier,
        autonomy_mode="supervised",
        approver_roles=list(current.approver_roles or []),
        executor_roles=list(current.executor_roles or []),
        undo_window_seconds=current.undo_window_seconds,
        version=current.version + 1,
        is_current=True,
        changed_by_role="Autonomy Guard",
        changed_by_name="Automatic Failure Demotion",
        change_reason=reason.strip(),
        created_at_utc=utcnow(),
    )
    db.add(next_policy)
    db.flush()
    _audit_autonomy(
        db,
        plant_id=plant_id,
        actor=system_actor,
        kind="autonomy_auto_demoted",
        message=f"Demoted {action_kind} from auto to supervised: {reason.strip()}",
        details={"action_kind": action_kind, "previous_version": current.version, "new_version": next_policy.version},
    )
    return next_policy


def _audit_autonomy(
    db: Session,
    *,
    plant_id: str,
    actor: ActorContext,
    kind: str,
    message: str,
    details: dict[str, Any],
) -> None:
    ts = utcnow()
    ev_hash = hashlib.sha256(f"{plant_id}:{kind}:{ts.isoformat()}:{message}".encode("utf-8")).hexdigest()
    db.add(
        AuditEvent(
            plant_id=plant_id,
            case_id=None,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            actor_issuer=actor.issuer,
            actor_subject=actor.subject,
            kind=kind,
            message=message,
            details=details,
            created_at_utc=ts,
            event_hash=ev_hash,
        )
    )
