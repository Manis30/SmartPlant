from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, VALID_ROLES, assert_can_edit_config, resolve_actor, resolve_plant_id
from app.core.time_utils import to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import (
    AssetDependency,
    ApprovalRecord,
    CopilotMessage,
    CopilotSession,
    IncidentCase,
    MeterBoundary,
    Plant,
    PlantActionPolicy,
    LineBaselineSec,
    ProductionLine,
    RuleThreshold,
    WorkAction,
)
from app.schemas.api import (
    CopilotChatRequest,
    CustomerAgreedBaselineRequest,
    MeterBoundaryUpdateRequest,
    PlantActionPolicyUpdateRequest,
    PriorityWeightsRequest,
    ThresholdUpdateRequest,
)
from app.services.agent_observability import record_agent_run, record_failed_agent_run_isolated
from app.services.config_service import CONFIG_KEYS, valid_numeric_config
from app.llm import llm_gateway
from app.services.recovery_coordinator import log_audit

router = APIRouter()

ACTION_POLICY_KINDS = {
    "notify_owner", "open_or_correlate_case", "record_evidence", "create_pending_mv_record",
    "schedule_recheck", "prod_restart_check", "tag_data_quality", "reassign_followup", "equipment_isolation",
    "overtime", "reassignment", "schedule_change", "vendor_dispatch", "repair_downtime",
    "repair_execution", "ehs_clearance", "ehs_hazard_clearance", "ut_restore", "wf_assign",
    "wf_replace", "ehs_capa", "en_standby_cut", "en_air_leak_repair", "en_tou_shift",
    "en_pf_correction", "plc_write", "scada_control", "interlock_override",
}
NEVER_EXECUTABLE_ACTION_KINDS = {"plc_write", "scada_control", "interlock_override"}


@router.get("/config/action-policies/autonomy-review")
def review_earned_autonomy(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Summarize live action outcomes and offer a conservative, human-approved policy suggestion."""
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    cutoff = utcnow() - timedelta(days=180)
    actions = db.scalars(
        select(WorkAction)
        .join(IncidentCase, IncidentCase.id == WorkAction.case_id)
        .where(
            IncidentCase.plant_id == plant_id,
            WorkAction.is_synthetic.is_(False),
            WorkAction.created_at_utc >= cutoff,
        )
    ).all()
    action_ids = [action.id for action in actions]
    approvals = db.scalars(select(ApprovalRecord).where(ApprovalRecord.action_id.in_(action_ids))).all() if action_ids else []
    actions_by_kind: dict[str, list[WorkAction]] = defaultdict(list)
    approvals_by_action: dict[str, list[ApprovalRecord]] = defaultdict(list)
    for action in actions:
        actions_by_kind[action.action_kind].append(action)
    for approval in approvals:
        if approval.action_id:
            approvals_by_action[approval.action_id].append(approval)

    policies = db.scalars(
        select(PlantActionPolicy)
        .where(PlantActionPolicy.plant_id == plant_id, PlantActionPolicy.is_current.is_(True))
        .order_by(PlantActionPolicy.action_kind)
    ).all()
    review_rows = []
    for policy in policies:
        kind_actions = actions_by_kind.get(policy.action_kind, [])
        terminal_actions = [action for action in kind_actions if action.status in {"Completed", "Failed"}]
        completed = sum(action.status == "Completed" for action in terminal_actions)
        failed = sum(action.status == "Failed" for action in terminal_actions)
        decisions = [
            approval
            for action in kind_actions
            for approval in approvals_by_action.get(action.id, [])
            if approval.status in {"Approved", "Rejected", "Revision Requested"}
        ]
        approved = sum(item.status == "Approved" for item in decisions)
        overridden = sum(item.status in {"Rejected", "Revision Requested"} for item in decisions)
        acceptance_rate = round(approved / len(decisions), 3) if decisions else None
        completion_rate = round(completed / len(terminal_actions), 3) if terminal_actions else None

        suggested_tier = None
        reason = "Insufficient live outcome history for an autonomy proposal."
        if (
            policy.action_kind == "reassign_followup"
            and policy.tier == 1
            and len(terminal_actions) >= 20
            and failed == 0
            and overridden == 0
            and completion_rate is not None
            and completion_rate >= 0.95
        ):
            suggested_tier = 0
            reason = "At least 20 live follow-ups completed without failure or recorded override in the review window."
        elif len(terminal_actions) >= 20:
            reason = "Live sample threshold reached, but the conservative success/override criteria for a tier change were not met."

        review_rows.append(
            {
                "action_kind": policy.action_kind,
                "current_tier": policy.tier,
                "policy_version": policy.version,
                "live_actions_in_window": len(kind_actions),
                "completed": completed,
                "failed": failed,
                "approval_decisions": len(decisions),
                "approved": approved,
                "rejected_or_revised": overridden,
                "acceptance_rate": acceptance_rate,
                "completion_rate": completion_rate,
                "suggested_tier": suggested_tier,
                "suggestion_reason": reason,
                "change_requires_manager_review": suggested_tier is not None,
            }
        )
    return {
        "plant_id": plant_id,
        "window_days": 180,
        "origin_filter": "live actions only; synthetic outcomes excluded",
        "minimum_action_sample": 20,
        "policies": review_rows,
        "automatic_policy_changes": False,
    }


@router.get("/config")
def get_plant_config(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    thresholds = db.scalars(
        select(RuleThreshold).where(RuleThreshold.plant_id == plant_id).order_by(RuleThreshold.category, RuleThreshold.key)
    ).all()
    deps = db.scalars(select(AssetDependency).where(AssetDependency.plant_id == plant_id)).all()
    boundaries = db.scalars(select(MeterBoundary).where(MeterBoundary.plant_id == plant_id)).all()
    policies = db.scalars(
        select(PlantActionPolicy)
        .where(PlantActionPolicy.plant_id == plant_id, PlantActionPolicy.is_current.is_(True))
        .order_by(PlantActionPolicy.action_kind)
    ).all()
    line_baselines = db.scalars(
        select(LineBaselineSec)
        .where(LineBaselineSec.plant_id == plant_id)
        .order_by(LineBaselineSec.line_id)
    ).all()
    return {
        "plant": {
            "id": plant.id,
            "name": plant.name,
            "manufacturing_type": plant.manufacturing_type,
            "timezone": plant.timezone,
            "currency_code": plant.currency_code,
            "currency_symbol": plant.currency_symbol,
            "unit_system": plant.unit_system,
            "overtime_hourly_rate": plant.overtime_hourly_rate,
            "config_version": plant.config_version,
            "priority_weights": plant.priority_weights,
        },
        "thresholds": [
            {
                "key": t.key,
                "category": t.category,
                "value_num": t.value_num,
                "value_text": t.value_text,
                "unit": t.unit,
                "description": t.description,
                "config_version": t.config_version,
            }
            for t in thresholds
        ],
        "line_baselines": [
            {
                "line_id": baseline.line_id,
                "baseline_sec": baseline.baseline_sec,
                "target_sec": baseline.target_sec,
                "agreement_status": baseline.agreement_status,
                "baseline_source": baseline.baseline_source,
                "evidence_reference": baseline.evidence_reference,
                "customer_agreed_by": baseline.customer_agreed_by,
                "customer_agreed_at_utc": to_plant_local_iso(baseline.customer_agreed_at_utc, plant.timezone),
                "effective_from_utc": to_plant_local_iso(baseline.effective_from_utc, plant.timezone),
            }
            for baseline in line_baselines
        ],
        "dependencies": [
            {
                "id": d.id,
                "upstream_asset_id": d.upstream_asset_id,
                "downstream_asset_id": d.downstream_asset_id,
                "downstream_line_id": d.downstream_line_id,
                "dependency_type": d.dependency_type,
                "criticality": d.criticality,
            }
            for d in deps
        ],
        "meter_boundaries": [
            {
                "id": m.id,
                "meter_code": m.meter_code,
                "asset_id": m.asset_id,
                "line_id": m.line_id,
                "boundary_type": m.boundary_type,
                "supports_idle_calc": m.supports_idle_calc,
                "supports_mv": m.supports_mv,
                "notes": m.notes,
            }
            for m in boundaries
        ],
        "action_policies": [
            {
                "action_kind": policy.action_kind,
                "tier": policy.tier,
                "approver_roles": policy.approver_roles,
                "executor_roles": policy.executor_roles,
                "undo_window_seconds": policy.undo_window_seconds,
                "version": policy.version,
                "changed_by_role": policy.changed_by_role,
                "changed_by_name": policy.changed_by_name,
                "change_reason": policy.change_reason,
                "created_at_local": to_plant_local_iso(policy.created_at_utc, plant.timezone),
            }
            for policy in policies
        ],
    }


@router.put("/config/lines/{line_id}/baseline/agreement")
def attest_customer_agreed_baseline(
    line_id: str,
    body: CustomerAgreedBaselineRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Record a human-attested customer baseline with its evidence locator and effective date."""
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    line = db.scalar(
        select(ProductionLine).where(ProductionLine.plant_id == plant_id, ProductionLine.id == line_id)
    )
    if not line:
        raise HTTPException(status_code=404, detail="Production line not found for selected plant.")
    baseline = db.scalar(
        select(LineBaselineSec).where(
            LineBaselineSec.plant_id == plant_id,
            LineBaselineSec.line_id == line_id,
        )
    )
    if baseline is None:
        baseline = LineBaselineSec(
            plant_id=plant_id,
            line_id=line_id,
            baseline_sec=body.baseline_sec,
            target_sec=body.target_sec,
            history_30d=[],
        )
        db.add(baseline)
    baseline.baseline_sec = body.baseline_sec
    baseline.target_sec = body.target_sec
    baseline.agreement_status = "customer_agreed"
    baseline.baseline_source = "customer_attestation"
    baseline.evidence_reference = body.evidence_reference.strip()
    baseline.customer_agreed_by = actor.actor_name
    baseline.customer_agreed_at_utc = utcnow()
    baseline.effective_from_utc = body.effective_from_utc.astimezone(timezone.utc)
    plant = db.get(Plant, plant_id)
    if plant:
        plant.config_version += 1
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="config",
        message=f"Recorded customer-agreed SEC baseline for line {line_id} from {body.effective_from_utc.isoformat()} (evidence {body.evidence_reference.strip()})",
        details={"line_id": line_id, "evidence_reference": body.evidence_reference.strip()},
    )
    db.commit()
    return {
        "line_id": line_id,
        "baseline_sec": baseline.baseline_sec,
        "target_sec": baseline.target_sec,
        "agreement_status": baseline.agreement_status,
        "baseline_source": baseline.baseline_source,
        "evidence_reference": baseline.evidence_reference,
        "customer_agreed_by": baseline.customer_agreed_by,
        "customer_agreed_at_utc": to_plant_local_iso(baseline.customer_agreed_at_utc, plant.timezone if plant else "UTC"),
        "effective_from_utc": body.effective_from_utc.isoformat(),
    }


@router.put("/config/thresholds")
def update_threshold(
    body: ThresholdUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    plant = db.scalar(select(Plant).where(Plant.id == plant_id).with_for_update())
    if plant is None:
        raise HTTPException(status_code=404, detail="Plant not found")
    if body.key in CONFIG_KEYS and not valid_numeric_config(body.key, body.value_num):
        raise HTTPException(status_code=422, detail=f"Provide a valid numeric value for '{body.key}'.")
    row = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == plant_id, RuleThreshold.key == body.key))
    if not plant.is_synthetic and (not actor.issuer or not actor.subject):
        raise HTTPException(status_code=403, detail="Verified identity required for live configuration.")
    if not row:
        if plant.is_synthetic or body.key not in CONFIG_KEYS:
            raise HTTPException(status_code=404, detail=f"Threshold '{body.key}' not found for {plant_id}")
        row = RuleThreshold(plant_id=plant_id, key=body.key, category="rule")
        db.add(row)
    plant.config_version += 1
    if body.value_num is not None:
        row.value_num = body.value_num
    if body.value_text is not None:
        row.value_text = body.value_text
    row.config_version = plant.config_version
    row.updated_by = actor.role
    row.updated_at_utc = utcnow()
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        kind="config",
        message=f"Updated threshold '{body.key}' -> num={body.value_num}, text={body.value_text} (v{row.config_version})",
    )
    db.commit()
    return {"key": row.key, "value_num": row.value_num, "value_text": row.value_text, "config_version": row.config_version}


@router.put("/config/priority-weights")
def update_priority_weights(
    body: PriorityWeightsRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail="Plant not found")
    if not plant.is_synthetic and (not actor.issuer or not actor.subject):
        raise HTTPException(status_code=403, detail="Verified identity required for live configuration.")
    if sum(body.model_dump().values()) <= 0:
        raise HTTPException(status_code=422, detail="At least one priority weight must be positive.")
    plant.priority_weights = body.model_dump()
    plant.config_version += 1
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        kind="config",
        message=f"Updated priority ranking weights (v{plant.config_version})",
    )
    db.commit()
    return {"config_version": plant.config_version, "priority_weights": plant.priority_weights}


@router.put("/config/meter-boundaries/{boundary_id}")
def update_meter_boundary(
    boundary_id: str,
    body: MeterBoundaryUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    mb = db.get(MeterBoundary, boundary_id)
    if not mb or mb.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Meter boundary not found for plant")
    mb.supports_idle_calc = body.supports_idle_calc
    mb.supports_mv = body.supports_mv
    db.commit()
    return {"id": mb.id, "supports_idle_calc": mb.supports_idle_calc, "supports_mv": mb.supports_mv}


@router.put("/config/action-policies/{action_kind}")
def update_action_policy(
    action_kind: str,
    body: PlantActionPolicyUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    if action_kind not in ACTION_POLICY_KINDS:
        raise HTTPException(status_code=400, detail=f"Unknown action policy kind '{action_kind}'")
    plant = db.scalar(select(Plant).where(Plant.id == plant_id).with_for_update())
    if not plant:
        raise HTTPException(status_code=404, detail="Plant not found")
    hard_locked = {"plc_write", "scada_control", "interlock_override", "ehs_clearance", "ehs_hazard_clearance"}
    current = db.scalar(
        select(PlantActionPolicy).where(
            PlantActionPolicy.plant_id == plant_id,
            PlantActionPolicy.action_kind == action_kind,
            PlantActionPolicy.is_current.is_(True),
        )
    )
    creating = current is None
    if creating and body.executor_roles is None:
        raise HTTPException(status_code=422, detail="Provisioning a missing policy requires explicit executor_roles (use an empty list only for permanently blocked controls).")
    executor_roles = (
        body.executor_roles if body.executor_roles is not None
        else list(current.executor_roles or []) if current else []
    )
    if any(role not in VALID_ROLES for role in body.approver_roles + executor_roles):
        raise HTTPException(status_code=400, detail="Policy contains an unknown approver or executor role")
    if action_kind in hard_locked and body.tier != 4:
        raise HTTPException(status_code=400, detail=f"Action '{action_kind}' is permanently human-only at tier 4")
    if creating and action_kind in NEVER_EXECUTABLE_ACTION_KINDS and executor_roles:
        raise HTTPException(status_code=400, detail=f"Action '{action_kind}' must remain non-executable.")
    if creating and action_kind not in NEVER_EXECUTABLE_ACTION_KINDS and not executor_roles:
        raise HTTPException(status_code=400, detail="A new operational policy requires at least one explicit executor role.")
    approval_required = {
        "equipment_isolation", "overtime", "reassignment", "schedule_change", "vendor_dispatch",
        "repair_downtime", "repair_execution", "ehs_clearance", "ehs_hazard_clearance",
    }
    if action_kind in approval_required and body.tier < 2:
        raise HTTPException(status_code=400, detail=f"Action '{action_kind}' requires at least tier 2 human approval")
    if body.tier >= 2 and action_kind not in NEVER_EXECUTABLE_ACTION_KINDS and not body.approver_roles:
        raise HTTPException(status_code=400, detail="Tier-2+ policies require at least one explicit approver role.")
    if action_kind in NEVER_EXECUTABLE_ACTION_KINDS and executor_roles:
        raise HTTPException(status_code=400, detail=f"Action '{action_kind}' must remain non-executable.")
    if current:
        current.is_current = False
    latest_version = db.scalar(select(func.max(PlantActionPolicy.version)).where(
        PlantActionPolicy.plant_id == plant_id,
        PlantActionPolicy.action_kind == action_kind,
    )) or 0
    next_policy = PlantActionPolicy(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        action_kind=action_kind,
        tier=body.tier,
        approver_roles=body.approver_roles,
        executor_roles=executor_roles,
        undo_window_seconds=body.undo_window_seconds,
        version=int(latest_version) + 1,
        is_current=True,
        changed_by_role=actor.role,
        changed_by_name=actor.actor_name,
        change_reason=body.change_reason,
        created_at_utc=utcnow(),
    )
    db.add(next_policy)
    plant.config_version += 1
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        kind="action_policy",
        message=f"{'Provisioned' if creating else 'Updated'} action policy '{action_kind}' to tier {body.tier}, version {next_policy.version}: {body.change_reason}",
    )
    db.commit()
    return {
        "action_kind": next_policy.action_kind,
        "tier": next_policy.tier,
        "approver_roles": next_policy.approver_roles,
        "executor_roles": next_policy.executor_roles,
        "undo_window_seconds": next_policy.undo_window_seconds,
        "version": next_policy.version,
    }


@router.post("/copilot/chat")
def copilot_chat(
    body: CopilotChatRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Optional advisory Q&A grounded in persisted synthetic incident/plant state with deterministic fallback."""
    plant = db.get(Plant, plant_id)
    if not plant:
        raise HTTPException(status_code=404, detail=f"Plant '{plant_id}' not found")
    tz = plant.timezone
    case = None
    if body.case_id:
        case = db.get(IncidentCase, body.case_id)
        if not case or case.plant_id != plant_id:
            raise HTTPException(status_code=404, detail="Case not found for plant")
    else:
        case = db.scalar(
            select(IncidentCase)
            .where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed")
            .order_by(desc(IncidentCase.priority_score))
        )

    if body.session_id:
        session = db.get(CopilotSession, body.session_id)
        if not session or session.plant_id != plant_id:
            raise HTTPException(status_code=404, detail="Copilot session not found")
    else:
        session = CopilotSession(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            case_id=body.case_id,
            actor_role=actor.role,
            title=body.message[:80],
        )
        db.add(session)
        db.flush()

    open_cases = db.scalars(
        select(IncidentCase).where(IncidentCase.plant_id == plant_id, IncidentCase.status != "Closed")
    ).all()

    ctx = {
        "question": body.message,
        "open_case_count": len(open_cases),
        "focus_case": {
            "case_code": case.case_code,
            "title": case.title,
            "status": case.status,
            "priority": case.priority_rank_label,
            "priority_score": case.priority_score,
            "affected_lines": case.affected_lines,
            "equipment_recovered": case.equipment_recovered,
            "production_recovered": case.production_recovered,
            "next_investigation": case.next_investigation,
            "business_impact": case.business_impact,
        }
        if case
        else None,
    }
    run_started_utc = utcnow()
    fallback = (
        f"[Deterministic Advisory] Open cases: {len(open_cases)}. "
        + (
            f"Focus {case.case_code} ({case.status}, {case.priority_rank_label} {case.priority_score}/100): "
            f"{case.cause}. Affected lines: {', '.join(case.affected_lines or []) or 'none'}. "
            f"Equipment recovered: {case.equipment_recovered}; Production recovered: {case.production_recovered}."
            if case
            else "No active incidents."
        )
    )
    try:
        nar = llm_gateway.generate_advisory_text(
            plant_id=plant_id,
            case_id=case.id if case else None,
            is_synthetic=case.is_synthetic if case else False,
            purpose="Operator Q&A explanation",
            system_prompt="You are SmartPlant AI's advisory copilot. Answer strictly from the provided plant context and respect its synthetic/live provenance. Never claim live PLC writes or unverified ROI.",
            evidence_context=ctx,
            fallback_text=fallback,
        )
    except Exception as exc:
        record_failed_agent_run_isolated(
            plant_id=plant_id,
            agent_name="CopilotAgent",
            trigger_kind="copilot_chat",
            started_at_utc=run_started_utc,
            case_id=case.id if case else None,
            exc=exc,
            summary="Unhandled error during copilot advisory generation.",
        )
        raise

    last_seq = db.scalar(
        select(CopilotMessage.seq)
        .where(CopilotMessage.session_id == session.id)
        .order_by(desc(CopilotMessage.seq))
        .limit(1)
    ) or 0

    db.add(
        CopilotMessage(
            id=str(uuid.uuid4()),
            session_id=session.id,
            seq=last_seq + 1,
            role="user",
            content=body.message,
            source="user",
        )
    )
    db.add(
        CopilotMessage(
            id=str(uuid.uuid4()),
            session_id=session.id,
            seq=last_seq + 2,
            role="assistant",
            content=nar.text,
            source=nar.source,
            citations=[case.case_code] if case else [],
        )
    )
    has_model_error = bool(
        nar.fallback_used and nar.failure_category
        and nar.failure_category not in {"domo_not_configured", "unstructured_input_withheld"}
    )
    record_agent_run(
        db,
        plant_id=plant_id,
        agent_name="CopilotAgent",
        trigger_kind="copilot_chat",
        started_at_utc=run_started_utc,
        ended_at_utc=utcnow(),
        status="partial" if has_model_error else "succeeded",
        case_id=case.id if case else None,
        decision_mode="model_advisory_with_fallback" if nar.source == "domo_ai" else "deterministic",
        model_used=(nar.source == "domo_ai"),
        model_provider=nar.model_provider,
        model_id=nar.model_id,
        model_version=nar.model_version,
        evidence_ids=[case.case_code] if case else [],
        failure_category=nar.failure_category if has_model_error else None,
        retry_count=max(0, nar.attempts - 1),
        retry_or_fallback_outcome="deterministic_fallback_used" if nar.fallback_used else "model_succeeded",
        summary=f"Copilot response generated via {nar.source}.",
    )
    session.updated_at_utc = utcnow()
    db.commit()

    return {
        "session_id": session.id,
        "answer": nar.text,
        "source": nar.source,
        "model_id": nar.model_id,
        "citations": [case.case_code] if case else [],
        "created_at_local": to_plant_local_iso(utcnow(), tz),
    }


@router.get("/copilot/sessions")
def list_copilot_sessions(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> list[dict[str, Any]]:
    sessions = db.scalars(
        select(CopilotSession)
        .where(CopilotSession.plant_id == plant_id)
        .order_by(desc(CopilotSession.updated_at_utc))
        .limit(20)
    ).all()
    out = []
    for s in sessions:
        msgs = db.scalars(
            select(CopilotMessage).where(CopilotMessage.session_id == s.id).order_by(CopilotMessage.seq)
        ).all()
        out.append(
            {
                "id": s.id,
                "title": s.title,
                "case_id": s.case_id,
                "actor_role": s.actor_role,
                "messages": [
                    {"seq": m.seq, "role": m.role, "content": m.content, "source": m.source, "citations": m.citations}
                    for m in msgs
                ],
            }
        )
    return out
