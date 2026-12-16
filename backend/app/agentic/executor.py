"""Unified Authoritative Executor consolidating all agent-triggered digital tools and action dispatches."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agentic.autonomy import is_execution_halted, record_shadow_decision
from app.agentic.safety_critic import (
    ExecutionAuthorization,
    action_param_hash,
    build_execution_authorization,
)
from app.core.security import ActorContext
from app.core.time_utils import ensure_utc
from app.models import AuditEvent, IncidentCase, WorkAction
from app.services.config_service import get_action_policy
from app.services.event_bus import live_bus


def execute_authorized_action(
    db: Session,
    *,
    case: IncidentCase,
    action: WorkAction,
    actor: ActorContext,
    now_utc: datetime,
    authorization: ExecutionAuthorization | None = None,
    is_agent_execution: bool = False,
) -> dict[str, Any]:
    """
    Validate pre-issued authorization (expiry, params, snapshot hash) and current DB policy/critic,
    then durably record authorized execution once via PostgreSQL AuditEvent + LiveStreamOutbox.
    """
    from app.services.recovery_coordinator import _action_plan_snapshot_hash, log_audit

    now = ensure_utc(now_utc)
    if authorization is not None:
        if ensure_utc(authorization.expires_at_utc) < now:
            raise ValueError("Execution authorization expired before dispatch.")
        if (
            authorization.plant_id != case.plant_id
            or authorization.case_id != case.id
            or authorization.action_id != action.id
        ):
            raise ValueError("Execution authorization scope does not match target case/action.")
        if authorization.action_param_hash != action_param_hash(action):
            raise ValueError("Action parameters changed after authorization.")
        if authorization.plan_snapshot_hash != _action_plan_snapshot_hash(action):
            raise ValueError("Action plan snapshot changed after authorization.")

    fresh = build_execution_authorization(
        db,
        case=case,
        action=action,
        actor=actor,
        now_utc=now,
        is_agent_execution=is_agent_execution,
    )

    prior_execs = db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.plant_id == case.plant_id,
            AuditEvent.case_id == case.id,
            AuditEvent.kind == "execution_authorized_executed",
        )
        .order_by(AuditEvent.id.desc())
        .limit(50)
    ).all()
    if any(
        isinstance(ev.details, dict) and ev.details.get("idempotency_key") == fresh.idempotency_key
        for ev in prior_execs
    ):
        return {
            "action_id": action.id,
            "executed": False,
            "idempotent_replay": True,
            "idempotency_key": fresh.idempotency_key,
            "authorization": fresh.model_dump(mode="json"),
        }

    log_audit(
        db,
        plant_id=case.plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="execution_authorized_executed",
        message=f"Authorized execution recorded for {action.action_code} ({action.action_kind}).",
        at_utc=now,
        details={
            "action_id": action.id,
            "action_kind": action.action_kind,
            "option_id": fresh.option_id,
            "idempotency_key": fresh.idempotency_key,
            "plan_snapshot_hash": fresh.plan_snapshot_hash,
            "action_param_hash": fresh.action_param_hash,
            "policy_version": fresh.policy_version,
            "approval_id": fresh.approval_id,
            "autonomy_mode": fresh.autonomy_mode,
        },
    )
    live_bus.emit_durable(
        db,
        event_type="execution_authorized",
        data={
            "plant_id": case.plant_id,
            "case_id": case.id,
            "action_id": action.id,
            "action_kind": action.action_kind,
            "idempotency_key": fresh.idempotency_key,
            "autonomy_mode": fresh.autonomy_mode,
            "is_synthetic": case.is_synthetic,
        },
        plant_id=case.plant_id,
        case_id=case.id,
    )
    return {
        "action_id": action.id,
        "executed": True,
        "idempotent_replay": False,
        "idempotency_key": fresh.idempotency_key,
        "authorization": fresh.model_dump(mode="json"),
    }


def execute_authorized_digital_tool(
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
    """Single authoritative entry point for reversible allow-listed digital tool dispatch."""
    from app.services.recovery_coordinator import (
        AGENT_TOOLS_POLICY,
        _dispatch_digital_tool_side_effect,
        log_audit,
    )

    if tool_name not in AGENT_TOOLS_POLICY["auto_allowed_digital"]:
        raise ValueError(
            f"Tool '{tool_name}' is not in auto_allowed_digital policy and cannot execute automatically."
        )
    if case is None or case.plant_id != plant_id:
        raise ValueError(f"Tool '{tool_name}' requires a valid case in plant '{plant_id}'.")
    if case.status == "Closed":
        raise ValueError(f"Tool '{tool_name}' blocked because case '{case.case_code}' is Closed.")

    halted, halt_reason = is_execution_halted(db, plant_id=plant_id, domain=case.primary_domain, action_kind=tool_name)
    if halted:
        raise ValueError(f"Digital tool '{tool_name}' halted by safety kill switch: {halt_reason}")

    policy = get_action_policy(db, plant_id, tool_name)
    if policy is None or policy.tier != 0:
        raise ValueError(f"Automatic execution of '{tool_name}' is disabled by the current plant action policy.")

    mode = (policy.autonomy_mode or "supervised").strip().lower()
    if mode == "shadow":
        record_shadow_decision(
            db,
            plant_id=plant_id,
            case_id=case.id,
            action_kind=tool_name,
            domain=case.primary_domain,
            would_execute_payload={"recommendation_id": recommendation_id, "params": params or {}},
            is_synthetic=case.is_synthetic,
        )
        return {
            "tool": tool_name,
            "auto_executed": False,
            "idempotent_replay": False,
            "shadow_mode_blocked": True,
            "recommendation_id": recommendation_id,
        }

    executed = _dispatch_digital_tool_side_effect(
        db,
        tool_name=tool_name,
        plant_id=plant_id,
        case=case,
        actor=actor,
        now_utc=now_utc,
        recommendation_id=recommendation_id,
        params=params,
    )
    if not executed:
        return {
            "tool": tool_name,
            "auto_executed": False,
            "idempotent_replay": True,
            "recommendation_id": recommendation_id,
        }

    log_audit(
        db,
        plant_id=plant_id,
        case_id=case.id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="digital_tool_auto",
        message=f"Executed allow-listed digital tool '{tool_name}' via unified Executor (rec={recommendation_id or 'none'}).",
        at_utc=now_utc,
        details={"tool_name": tool_name, "recommendation_id": recommendation_id, "policy_version": policy.version},
    )
    live_bus.emit_durable(
        db,
        event_type="digital_tool_executed",
        data={
            "plant_id": plant_id,
            "case_id": case.id,
            "tool": tool_name,
            "recommendation_id": recommendation_id,
            "is_synthetic": case.is_synthetic,
        },
        plant_id=plant_id,
        case_id=case.id,
    )
    return {
        "tool": tool_name,
        "auto_executed": True,
        "idempotent_replay": False,
        "recommendation_id": recommendation_id,
    }


def execute_case_graph_stage(
    db: Session,
    *,
    case: IncidentCase,
    actor: ActorContext,
    now_utc: datetime,
    limit: int = 24,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate and dispatch authorized actions for a case cleanly inside the graph execute stage."""
    actions = db.scalars(
        select(WorkAction).where(
            WorkAction.case_id == case.id,
            WorkAction.is_synthetic.is_(case.is_synthetic),
        ).order_by(WorkAction.created_at_utc.desc()).limit(limit)
    ).all()
    exec_results = [{"id": a.id, "status": a.status} for a in actions]
    auth_checks: list[dict[str, Any]] = []
    for action in actions:
        if action.status in {"Assigned", "In Progress"}:
            try:
                res = execute_authorized_action(
                    db, case=case, action=action, actor=actor, now_utc=now_utc, is_agent_execution=True,
                )
                auth_data = res["authorization"]
                auth_checks.append({
                    "action_id": action.id,
                    "authorized": True,
                    "executed": res["executed"],
                    "idempotent_replay": res["idempotent_replay"],
                    "policy_version": auth_data["policy_version"],
                    "snapshot_hash": auth_data["plan_snapshot_hash"],
                    "action_param_hash": auth_data["action_param_hash"],
                    "idempotency_key": auth_data["idempotency_key"],
                })
            except ValueError as exc:
                auth_checks.append({"action_id": action.id, "authorized": False, "reason": str(exc)[:180]})
    return exec_results, auth_checks
