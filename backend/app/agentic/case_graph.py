"""Checkpointed advisory 12-stage case graph. Authoritative operations stay in existing services."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime
from typing import Any
from typing_extensions import TypedDict

from sqlalchemy import case as sql_case, func, select, text
from sqlalchemy.orm import Session

from app.agentic.investigator import (
    compute_case_version_token,
    investigate_case,
    investigate_case_bounded,
    perform_detached_investigation,
)
from app.core.security import ActorContext
from app.core.time_utils import utcnow
from app.db.session import set_plant_scope
from app.models import (
    AgentRunStep,
    ApprovalRecord,
    AuditEvent,
    EvidenceRef,
    IncidentCase,
    RecoveryVerificationWindow,
    SourceEvent,
    VerificationRecord,
    WorkAction,
)
from app.services.agent_observability import record_agent_run
from app.services.recovery_coordinator import _acquire_xact_lock

_VERSION = "2"
_LIMIT = 24
_MAX_GRAPH_STEPS = 20
CASE_GRAPH_STAGES = (
    "ingest_correlate",
    "investigate",
    "propose",
    "optimize",
    "critique",
    "rank",
    "route",
    "await_approval",
    "execute",
    "verify",
    "close_or_reopen",
    "learn",
)


class CaseGraphState(TypedDict, total=False):
    case_id: str
    tenant_id: str
    plant_id: str
    is_synthetic: bool
    case_status: str
    trigger_event_ids: list[str]
    source_event_ids: list[str]
    evidence_ids: list[str]
    options: list[dict[str, Any]]
    ranked_plan_id: str | None
    plan_snapshot_hash: str | None
    solver_results: list[dict[str, Any]]
    verdicts: list[dict[str, Any]]
    approval_state: list[dict[str, Any]]
    tier_decision: list[dict[str, Any]]
    autonomy_decision: dict[str, Any]
    authorization_checks: list[dict[str, Any]]
    execution_results: list[dict[str, str]]
    verification_results: list[dict[str, str]]
    learned_action_ids: list[str]
    stale_plan_invalidated: bool
    missing_evidence: list[str]
    investigation: dict[str, Any]
    truncated: bool
    step_count: int
    errors: list[str]
    outcome: str
    outbox_id: int


def collect_case_state(db: Session, case: IncidentCase, outbox_id: int) -> CaseGraphState:
    sources = db.scalars(select(SourceEvent.id).where(
        SourceEvent.plant_id == case.plant_id, SourceEvent.case_id == case.id,
        SourceEvent.is_synthetic.is_(case.is_synthetic), SourceEvent.dedupe_status == "accepted",
    ).order_by(SourceEvent.occurred_at_utc.desc(), SourceEvent.id.desc()).limit(_LIMIT + 1)).all()
    evidence = db.scalars(select(EvidenceRef.evidence_code).where(
        EvidenceRef.case_id == case.id, EvidenceRef.is_synthetic.is_(case.is_synthetic),
        EvidenceRef.quality_flag == "good",
    ).order_by(EvidenceRef.captured_at_utc.desc(), EvidenceRef.id.desc()).limit(_LIMIT + 1)).all()
    approvals = db.scalars(select(ApprovalRecord).where(ApprovalRecord.case_id == case.id).order_by(
        sql_case((ApprovalRecord.status == "Pending", 0), else_=1),
        ApprovalRecord.created_at_utc.desc(), ApprovalRecord.id.desc(),
    ).limit(_LIMIT + 1)).all()
    actions = db.scalars(select(WorkAction).where(
        WorkAction.case_id == case.id, WorkAction.is_synthetic.is_(case.is_synthetic),
    ).order_by(WorkAction.created_at_utc.desc(), WorkAction.id.desc()).limit(_LIMIT + 1)).all()
    checks = db.scalars(select(VerificationRecord).where(
        VerificationRecord.case_id == case.id,
    ).order_by(VerificationRecord.attempt.desc(), VerificationRecord.id.desc()).limit(_LIMIT + 1)).all()
    optimization = db.execute(select(
        AuditEvent.id,
        AuditEvent.kind,
        AuditEvent.details["input_hash"].as_string(),
        AuditEvent.details["result"]["status"].as_string(),
        AuditEvent.details["result"]["objective_numerator"].as_string(),
        AuditEvent.details["result"]["cost_minor"].as_string(),
    ).where(
        AuditEvent.plant_id == case.plant_id, AuditEvent.case_id == case.id,
        AuditEvent.kind.in_(("load_shift_scenario_evaluated", "shift_cover_scenario_evaluated",
                             "maintenance_window_scenario_evaluated")),
    ).order_by(AuditEvent.id.desc()).limit(5)).all()
    plan = case.business_impact or {}
    ranked_plan = {} if plan.get("recovery_option_plan_unavailable") else (plan.get("recovery_option_plan") or {})
    options = list(case.options_compared or [])[:_LIMIT]
    verdicts = [
        {"option_id": opt.get("option_id"), "safety_critic": opt.get("safety_critic")}
        for opt in options if isinstance(opt, dict) and "safety_critic" in opt
    ]
    return {
        "case_id": case.id,
        "tenant_id": case.plant_id,
        "plant_id": case.plant_id,
        "is_synthetic": case.is_synthetic,
        "case_status": case.status,
        "outbox_id": outbox_id,
        "options": options,
        "verdicts": verdicts,
        "solver_results": [
            {"audit_event_id": event_id, "kind": kind, "input_hash": input_hash, "status": status,
             "objective_numerator": int(cost) if cost else None,
             "cost_minor": int(cost_minor) if cost_minor else None}
            for event_id, kind, input_hash, status, cost, cost_minor in optimization
        ],
        "trigger_event_ids": list(sources[:_LIMIT]),
        "source_event_ids": list(sources[:_LIMIT]),
        "evidence_ids": list(evidence[:_LIMIT]),
        "ranked_plan_id": ranked_plan.get("plan_id"),
        "plan_snapshot_hash": ranked_plan.get("plan_snapshot_hash"),
        "approval_state": [
            {"id": row.id, "action_id": row.action_id, "status": row.status,
             "plan_snapshot_hash": row.plan_snapshot_hash, "policy_version": row.policy_version}
            for row in approvals[:_LIMIT]
        ],
        "tier_decision": [
            {"action_id": row.id, "action_kind": row.action_kind, "requires_approval": row.requires_approval}
            for row in actions[:_LIMIT]
        ],
        "execution_results": [{"id": row.id, "status": row.status} for row in actions[:_LIMIT]],
        "verification_results": [
            {"id": row.id, "domain": row.domain, "status": row.status} for row in checks[:_LIMIT]
        ],
        "stale_plan_invalidated": False,
        "step_count": 0,
        "errors": [],
        "truncated": any(len(items) > _LIMIT for items in (sources, evidence, approvals, actions, checks)),
    }


def _record_step(
    steps: list[tuple[str, datetime, datetime]],
    step_details: dict[str, dict[str, Any]] | None,
    node: str,
    started: datetime,
    detail: dict[str, Any],
) -> int:
    steps.append((node, started, utcnow()))
    if step_details is not None:
        step_details[node] = detail
    return len(steps)


def build_case_graph(
    checkpointer: Any,
    *,
    snapshot: CaseGraphState,
    steps: list[tuple[str, datetime, datetime]],
    db: Session | None = None,
    actor: ActorContext | None = None,
    step_details: dict[str, dict[str, Any]] | None = None,
) -> Any:
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import interrupt

    def _case_row() -> IncidentCase | None:
        if db is None:
            return None
        return db.scalar(
            select(IncidentCase).where(
                IncidentCase.id == snapshot["case_id"],
                IncidentCase.plant_id == snapshot["plant_id"],
            )
        )

    def ingest_correlate(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        prior_sources = set(state.get("source_event_ids") or ())
        prior_evidence = set(state.get("evidence_ids") or ())
        new_sources = set(snapshot.get("source_event_ids") or ())
        new_evidence = set(snapshot.get("evidence_ids") or ())
        new_evidence_arrived = bool(
            (prior_sources and new_sources != prior_sources)
            or (prior_evidence and new_evidence != prior_evidence)
        )
        refreshed = dict(snapshot)
        if db is not None:
            case = _case_row()
            if case is not None:
                refreshed = dict(collect_case_state(db, case, int(snapshot.get("outbox_id") or 0)))
                if snapshot.get("investigation"):
                    refreshed["investigation"] = snapshot["investigation"]
                if new_evidence_arrived and isinstance(case.business_impact, dict) and case.business_impact.get("recovery_option_plan"):
                    impact = dict(case.business_impact)
                    impact["recovery_plan_stale_on_new_evidence"] = True
                    case.business_impact = impact
        raw_sources = refreshed.get("source_event_ids")
        raw_evidence = refreshed.get("evidence_ids")
        step_num = _record_step(
            steps,
            step_details,
            "ingest_correlate",
            started,
            {
                "source_count": len(raw_sources) if isinstance(raw_sources, list) else 0,
                "evidence_count": len(raw_evidence) if isinstance(raw_evidence, list) else 0,
                "new_evidence_arrived": new_evidence_arrived,
            },
        )
        return {
            **refreshed,  # type: ignore[typeddict-item]
            "stale_plan_invalidated": new_evidence_arrived,
            "step_count": step_num,
        }

    def investigate(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        errors = list(state.get("errors") or ())
        investigation_data = dict(state.get("investigation") or {})
        truncated = bool(state.get("truncated", False))
        missing = list(investigation_data.get("missing_evidence") or ())
        selected_skills: list[dict[str, str]] = []
        if db is not None:
            from app.agentic.skills import skill_registry

            case = _case_row()
            if case is not None:
                selected_skills = [
                    {"skill_id": s.skill_id, "version": s.version}
                    for s in skill_registry.select_skills_for_case(case)
                ]
            if not investigation_data and case is not None:
                rep = investigate_case_bounded(
                    db, plant_id=case.plant_id, case_id=case.id, now_utc=started, allow_llm=False,
                )
                investigation_data = rep.model_dump(mode="json")
                missing = list(rep.missing_evidence)
                truncated = truncated or rep.truncated
        if not state.get("source_event_ids"):
            missing.append("no_accepted_source_event")
        if not state.get("evidence_ids"):
            missing.append("no_good_quality_case_evidence")
        if not state.get("ranked_plan_id"):
            missing.append("no_available_ranked_plan")
        if len(steps) >= _MAX_GRAPH_STEPS - 2:
            truncated = True
            errors.append("graph_step_budget_approached")
        step_num = _record_step(
            steps,
            step_details,
            "investigate",
            started,
            {
                "hypothesis_count": len(investigation_data.get("hypotheses") or ()),
                "missing_evidence_count": len(dict.fromkeys(missing)),
                "truncated": truncated,
                "selected_skills": selected_skills,
                "tools_selected": list(investigation_data.get("tools_selected") or ()),
                "provider_used": investigation_data.get("provider_used", "deterministic_fallback"),
                "model_id": investigation_data.get("model_id"),
                "latency_ms": investigation_data.get("latency_ms"),
                "token_usage": investigation_data.get("token_usage") or {},
                "fallback_reason": investigation_data.get("fallback_reason"),
                "evidence_completeness": investigation_data.get("evidence_completeness") or {},
            },
        )
        return {
            **state,
            "investigation": investigation_data,
            "missing_evidence": list(dict.fromkeys(missing)),
            "truncated": truncated,
            "errors": errors,
            "outcome": "under_review",
            "step_count": step_num,
        }

    def propose(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        options = list(state.get("options") or ())
        recommendations: list[dict[str, Any]] = []
        if db is not None:
            from app.services.recovery_coordinator import _validate_recommendations

            case = _case_row()
            if case is not None and case.recommendations:
                recommendations = _validate_recommendations(list(case.recommendations))
                case.recommendations = recommendations
        step_num = _record_step(
            steps,
            step_details,
            "propose",
            started,
            {"recommendation_count": len(recommendations), "option_count": len(options)},
        )
        return {"options": options, "step_count": step_num}

    def optimize(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        solver_rows = list(state.get("solver_results") or ())
        checked_rows: list[dict[str, Any]] = []
        if db is not None:
            from app.optimization.checker import check_load_schedule
            from app.optimization.load_shift import LoadAssignment, LoadShiftProblem
            from app.optimization.maintenance import (
                MaintenanceAssignment,
                MaintenanceProblem,
                check_maintenance_schedule,
            )
            from app.optimization.shift_cover import (
                ShiftCoverProblem,
                StaffingCandidate,
                check_coverage,
            )

            case = _case_row()
            if case is not None:
                audits = db.scalars(
                    select(AuditEvent).where(
                        AuditEvent.plant_id == case.plant_id,
                        AuditEvent.case_id == case.id,
                        AuditEvent.kind.in_((
                            "load_shift_scenario_evaluated",
                            "shift_cover_scenario_evaluated",
                            "maintenance_window_scenario_evaluated",
                        )),
                    ).order_by(AuditEvent.id.desc()).limit(5)
                ).all()
                for row in audits:
                    raw_details = row.details
                    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
                    raw_result = details.get("result")
                    result_obj: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
                    raw_inputs = details.get("inputs")
                    inputs: dict[str, Any] = raw_inputs if isinstance(raw_inputs, dict) else {}
                    solver_status = str(result_obj.get("status") or "").lower()
                    item: dict[str, Any] = {
                        "audit_event_id": row.id,
                        "kind": row.kind,
                        "input_hash": details.get("input_hash"),
                        "status": solver_status or None,
                        "objective_numerator": result_obj.get("objective_numerator"),
                        "cost_minor": result_obj.get("cost_minor"),
                    }
                    raw_assignments = result_obj.get("assignments")
                    if solver_status in {"infeasible", "timeout", "unavailable", "checker_rejected", "unknown"}:
                        item["independent_check_ok"] = False
                        item["independent_reasons"] = [f"solver_non_executable:{solver_status}"]
                    elif row.kind == "load_shift_scenario_evaluated":
                        raw_problem = inputs.get("problem")
                        if isinstance(raw_problem, dict) and isinstance(raw_assignments, list):
                            try:
                                prob = LoadShiftProblem.model_validate(raw_problem)
                                assigns = [LoadAssignment.model_validate(a) for a in raw_assignments]
                                chk = check_load_schedule(prob, assigns)
                                item["independent_check_ok"] = len(chk.reasons) == 0
                                item["independent_reasons"] = chk.reasons
                            except Exception as exc:
                                item["independent_check_ok"] = False
                                item["independent_reasons"] = [type(exc).__name__]
                    elif row.kind == "shift_cover_scenario_evaluated":
                        if inputs and isinstance(raw_assignments, list):
                            try:
                                sc_prob = ShiftCoverProblem.model_validate(inputs)
                                sc_assigns = [StaffingCandidate.model_validate(a) for a in raw_assignments]
                                failures, _uncovered = check_coverage(sc_prob, sc_assigns)
                                item["independent_check_ok"] = len(failures) == 0
                                item["independent_reasons"] = failures
                            except Exception as exc:
                                item["independent_check_ok"] = False
                                item["independent_reasons"] = [type(exc).__name__]
                    elif row.kind == "maintenance_window_scenario_evaluated":
                        if inputs and isinstance(raw_assignments, list):
                            try:
                                m_prob = MaintenanceProblem.model_validate(inputs)
                                m_assigns = [MaintenanceAssignment.model_validate(a) for a in raw_assignments]
                                failures, _cost, _binding = check_maintenance_schedule(m_prob, m_assigns)
                                item["independent_check_ok"] = len(failures) == 0
                                item["independent_reasons"] = failures
                            except Exception as exc:
                                item["independent_check_ok"] = False
                                item["independent_reasons"] = [type(exc).__name__]
                    checked_rows.append(item)
        final_solvers = checked_rows if checked_rows else solver_rows
        step_num = _record_step(
            steps,
            step_details,
            "optimize",
            started,
            {"solver_runs_evaluated": len(final_solvers)},
        )
        return {"solver_results": final_solvers, "step_count": step_num}

    def critique(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        verdicts: list[dict[str, Any]] = list(state.get("verdicts") or ())
        domain_map = {
            "load_shift_scenario_evaluated": "energy",
            "shift_cover_scenario_evaluated": "workforce",
            "maintenance_window_scenario_evaluated": "utilities",
        }
        failed_solver_domains = {
            domain_map[str(s.get("kind") or "")]: list(s.get("independent_reasons") or ["solver_failed_check"])
            for s in (state.get("solver_results") or ())
            if s.get("kind") in domain_map and s.get("independent_check_ok") is False
        }
        if db is not None:
            from app.agentic.safety_critic import critique_option

            case = _case_row()
            if case is not None:
                actions = db.scalars(
                    select(WorkAction).where(
                        WorkAction.case_id == case.id,
                        WorkAction.is_synthetic.is_(case.is_synthetic),
                        WorkAction.status.notin_(["Superseded", "Failed"]),
                    ).order_by(WorkAction.created_at_utc.asc())
                ).all()
                actions_by_rec: dict[str, list[WorkAction]] = {}
                for act in actions:
                    if act.recommendation_id:
                        actions_by_rec.setdefault(act.recommendation_id, []).append(act)
                critiqued: list[dict[str, Any]] = []
                for rec in list(case.recommendations or []):
                    if not isinstance(rec, dict):
                        continue
                    rec_id = str(rec.get("id") or "")
                    rec_domain = str(rec.get("domain") or "").lower()
                    rec_actions = actions_by_rec.get(rec_id)
                    linked: list[WorkAction | None] = list(rec_actions) if rec_actions else [None]
                    for crit_act in linked:
                        res = critique_option(db, case=case, recommendation=rec, now_utc=started, action=crit_act)
                        status_val = res.status
                        issues_list = [i.model_dump(mode="json") for i in res.issues]
                        if rec_domain in failed_solver_domains:
                            status_val = "blocked"
                            issues_list.append({
                                "code": "solver_independent_check_failed",
                                "severity": "block",
                                "source": "optimization_checker",
                                "message": f"Independent checker failed for {rec_domain} optimization: {', '.join(failed_solver_domains[rec_domain])}",
                                "evidence_ids": [],
                            })
                        critiqued.append({
                            "recommendation_id": rec_id,
                            "action_id": crit_act.id if crit_act else None,
                            "status": status_val,
                            "issues": issues_list,
                            "policy_version": res.policy_version,
                            "rule_version": res.rule_version,
                            "evaluated_evidence_ids": res.evaluated_evidence_ids,
                        })
                verdicts = critiqued
        blocked_count = sum(1 for v in verdicts if v.get("status") != "feasible")
        step_num = _record_step(
            steps,
            step_details,
            "critique",
            started,
            {"verdicts_evaluated": len(verdicts), "non_feasible_count": blocked_count},
        )
        return {"verdicts": verdicts, "step_count": step_num}

    def rank(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        ranked_id = state.get("ranked_plan_id")
        plan_hash = state.get("plan_snapshot_hash")
        options = list(state.get("options") or ())
        if db is not None:
            from app.services.recovery_coordinator import _rank_and_persist_case_recovery_plan

            case = _case_row()
            if case is not None and (case.recommendations or case.options_compared):
                plan = _rank_and_persist_case_recovery_plan(db, case=case, now_utc=started)
                ranked_id = plan.get("plan_id")
                plan_hash = plan.get("plan_snapshot_hash")
                options = list(plan.get("ranked_options") or ())[:_LIMIT]
                if isinstance(case.business_impact, dict) and case.business_impact.get("recovery_plan_stale_on_new_evidence"):
                    bi = dict(case.business_impact)
                    bi.pop("recovery_plan_stale_on_new_evidence", None)
                    case.business_impact = bi
        step_num = _record_step(
            steps,
            step_details,
            "rank",
            started,
            {"ranked_plan_id": ranked_id, "ranked_options_count": len(options)},
        )
        return {
            "ranked_plan_id": ranked_id,
            "plan_snapshot_hash": plan_hash,
            "options": options,
            "step_count": step_num,
        }

    def route(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        tier_decision = list(state.get("tier_decision") or ())
        autonomy_decision: dict[str, Any] = {"halted": False, "requires_approval": False}
        if db is not None:
            from app.agentic.autonomy import is_execution_halted
            from app.services.config_service import get_action_policy

            case = _case_row()
            if case is not None:
                actions = db.scalars(
                    select(WorkAction).where(
                        WorkAction.case_id == case.id,
                        WorkAction.is_synthetic.is_(case.is_synthetic),
                        WorkAction.status.notin_(["Superseded", "Failed"]),
                    ).order_by(WorkAction.created_at_utc.asc()).limit(_LIMIT)
                ).all()
                decisions: list[dict[str, Any]] = []
                any_halted = False
                any_approval = False
                for act in actions:
                    pkey = act.restricted_action_type or act.action_kind
                    policy = get_action_policy(db, case.plant_id, pkey)
                    halted, halt_reason = is_execution_halted(db, plant_id=case.plant_id, domain=act.domain, action_kind=pkey)
                    any_halted = any_halted or halted
                    any_approval = any_approval or bool(act.requires_approval)
                    decisions.append({
                        "action_id": act.id,
                        "action_kind": act.action_kind,
                        "restricted_action_type": act.restricted_action_type,
                        "requires_approval": act.requires_approval,
                        "policy_tier": int(policy.tier) if policy else None,
                        "autonomy_mode": policy.autonomy_mode if policy else "supervised",
                        "halted": halted,
                        "halt_reason": halt_reason,
                    })
                tier_decision = decisions
                autonomy_decision = {"halted": any_halted, "requires_approval": any_approval}
        step_num = _record_step(
            steps,
            step_details,
            "route",
            started,
            {"action_routes": len(tier_decision), **autonomy_decision},
        )
        return {"tier_decision": tier_decision, "autonomy_decision": autonomy_decision, "step_count": step_num}

    def choose_route(state: CaseGraphState) -> str:
        return (
            "await_approval" if state.get("case_status") != "Closed"
            and any(row["status"] == "Pending" for row in state.get("approval_state", []))
            else "execute"
        )

    def await_approval(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        pending_ids = [row["id"] for row in state.get("approval_state", []) if row["status"] == "Pending"]
        _record_step(
            steps,
            step_details,
            "await_approval",
            started,
            {"pending_approval_ids": pending_ids},
        )
        interrupt({
            "reason": "await_authenticated_approval",
            "case_id": state["case_id"],
            "approval_ids": pending_ids,
            "plan_snapshot_hash": state.get("plan_snapshot_hash"),
        })
        # Resume is only a wake-up. ingest_correlate refreshes authoritative DB state.
        return {}

    def execute(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        exec_results = list(state.get("execution_results") or ())
        auth_checks: list[dict[str, Any]] = []
        if db is not None:
            from app.agentic.executor import execute_case_graph_stage

            case = _case_row()
            if case is not None:
                graph_actor = actor or ActorContext(
                    role="Plant Manager",
                    actor_name="CaseGraph Supervisor",
                    plant_id=case.plant_id,
                    is_synthetic_role_switch=False,
                    auth_mode="system",
                    allowed_plant_ids=(case.plant_id,),
                )
                exec_results, auth_checks = execute_case_graph_stage(
                    db, case=case, actor=graph_actor, now_utc=started, limit=_LIMIT,
                )
        step_num = _record_step(
            steps,
            step_details,
            "execute",
            started,
            {"execution_count": len(exec_results), "authorization_checks": auth_checks},
        )
        return {"execution_results": exec_results, "authorization_checks": auth_checks, "step_count": step_num}

    def verify(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        verif_results = list(state.get("verification_results") or ())
        window_status: str | None = None
        if db is not None:
            case = _case_row()
            if case is not None:
                checks = db.scalars(
                    select(VerificationRecord).where(VerificationRecord.case_id == case.id)
                    .order_by(VerificationRecord.attempt.desc(), VerificationRecord.id.desc())
                    .limit(_LIMIT)
                ).all()
                verif_results = [{"id": r.id, "domain": r.domain, "status": r.status} for r in checks]
                window = db.scalar(
                    select(RecoveryVerificationWindow).where(
                        RecoveryVerificationWindow.case_id == case.id,
                    ).order_by(RecoveryVerificationWindow.started_at_utc.desc()).limit(1)
                )
                if window is not None:
                    window_status = window.status
        step_num = _record_step(
            steps,
            step_details,
            "verify",
            started,
            {"verification_records": len(verif_results), "window_status": window_status},
        )
        return {"verification_results": verif_results, "step_count": step_num}

    def close_or_reopen(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        case_status = state.get("case_status")
        if db is not None:
            from app.services.impact_ledger import recalculate_case_impact_ledger

            case = _case_row()
            if case is not None:
                recalculate_case_impact_ledger(db, case=case, now_utc=started)
                case_status = case.status
        outcome = (
            "case_closed" if case_status == "Closed"
            else "awaiting_verification" if case_status in {"Pending Verification", "Verifying"}
            else "reopened" if case_status == "Verification Failed"
            else "observing_existing_actions" if state.get("execution_results")
            else "operator_review"
        )
        step_num = _record_step(
            steps,
            step_details,
            "close_or_reopen",
            started,
            {"case_status": case_status, "outcome": outcome},
        )
        return {"case_status": case_status or "", "outcome": outcome, "step_count": step_num}

    def learn(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        learned_ids: list[str] = []
        if db is not None:
            from app.agentic.autonomy import record_action_track_event

            case = _case_row()
            if case is not None:
                actions = db.scalars(
                    select(WorkAction).where(WorkAction.case_id == case.id)
                ).all()
                already_recorded = {
                    (row.details.get("work_action_id"), row.details.get("event"))
                    for row in db.scalars(
                        select(AuditEvent).where(
                            AuditEvent.plant_id == case.plant_id,
                            AuditEvent.case_id == case.id,
                            AuditEvent.kind == "graph_track_recorded",
                        )
                    ).all()
                    if isinstance(row.details, dict)
                }
                approved_action_ids = {
                    a_id for a_id in db.scalars(
                        select(ApprovalRecord.action_id).where(
                            ApprovalRecord.case_id == case.id,
                            ApprovalRecord.status == "Approved",
                            ApprovalRecord.action_id.is_not(None),
                        )
                    ).all()
                    if a_id
                }
                executed_action_ids = {
                    ev.details.get("action_id")
                    for ev in db.scalars(
                        select(AuditEvent).where(
                            AuditEvent.plant_id == case.plant_id,
                            AuditEvent.case_id == case.id,
                            AuditEvent.kind == "execution_authorized_executed",
                        )
                    ).all()
                    if isinstance(ev.details, dict) and ev.details.get("action_id")
                }

                def _emit_track(act: WorkAction, event_name: str) -> None:
                    if (act.id, event_name) in already_recorded:
                        return
                    record_action_track_event(
                        db,
                        plant_id=case.plant_id,
                        agent_name=f"CaseGraph/{act.domain}",
                        action_kind=act.restricted_action_type or act.action_kind,
                        event=event_name,
                    )
                    ev_hash = hashlib.sha256(
                        f"graph_track:{case.plant_id}:{case.id}:{act.id}:{event_name}".encode("utf-8")
                    ).hexdigest()
                    db.add(
                        AuditEvent(
                            plant_id=case.plant_id,
                            case_id=case.id,
                            actor_role="CaseGraph Supervisor",
                            actor_name="CaseGraph/learn",
                            kind="graph_track_recorded",
                            message=f"Recorded {event_name} track event for action {act.action_code}.",
                            details={"work_action_id": act.id, "event": event_name},
                            created_at_utc=started,
                            event_hash=ev_hash,
                        )
                    )
                    already_recorded.add((act.id, event_name))
                    learned_ids.append(act.id)

                for act in actions:
                    if act.id in approved_action_ids:
                        _emit_track(act, "approval")
                    if act.id in executed_action_ids:
                        _emit_track(act, "execution")
                    if case.status in {"Closed", "Verification Failed"} and act.status in {"Completed", "Failed"}:
                        outcome_ev = "verified_success" if (case.status == "Closed" and act.status == "Completed") else "verified_failure"
                        _emit_track(act, outcome_ev)
        step_num = _record_step(
            steps,
            step_details,
            "learn",
            started,
            {"learned_action_ids": learned_ids},
        )
        return {"learned_action_ids": learned_ids, "step_count": step_num}

    graph = StateGraph(CaseGraphState)
    graph.add_node("ingest_correlate", ingest_correlate)
    graph.add_node("investigate", investigate)
    graph.add_node("propose", propose)
    graph.add_node("optimize", optimize)
    graph.add_node("critique", critique)
    graph.add_node("rank", rank)
    graph.add_node("route", route)
    graph.add_node("await_approval", await_approval)
    graph.add_node("execute", execute)
    graph.add_node("verify", verify)
    graph.add_node("close_or_reopen", close_or_reopen)
    graph.add_node("learn", learn)

    graph.add_edge(START, "ingest_correlate")
    graph.add_edge("ingest_correlate", "investigate")
    graph.add_edge("investigate", "propose")
    graph.add_edge("propose", "optimize")
    graph.add_edge("optimize", "critique")
    graph.add_edge("critique", "rank")
    graph.add_edge("rank", "route")
    graph.add_conditional_edges("route", choose_route, ["await_approval", "execute"])
    graph.add_edge("await_approval", "ingest_correlate")
    graph.add_edge("execute", "verify")
    graph.add_edge("verify", "close_or_reopen")
    graph.add_edge("close_or_reopen", "learn")
    graph.add_edge("learn", END)
    return graph.compile(checkpointer=checkpointer)


def run_case_graph(db: Session, *, plant_id: str, case_id: str, outbox_id: int, allow_llm: bool = True) -> str:
    from langgraph.checkpoint.postgres import PostgresSaver
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.types import Command

    from app.agentic.scheduling import graph_enabled

    started = utcnow()
    set_plant_scope(db, plant_id)
    if not graph_enabled(db, plant_id):
        return "disabled"
    if db.scalar(text("SELECT current_user")) != "smartplant_worker":
        raise RuntimeError("Case graph requires the dedicated PostgreSQL worker role")
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if case is None:
        return "case_missing"

    connection = db.connection().connection.driver_connection
    if connection is None:
        raise RuntimeError("Missing underlying PostgreSQL driver connection for case graph checkpointing")
    saver = PostgresSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
    # Disable psycopg pipeline mode when sharing SQLAlchemy's worker transaction connection;
    # libpq pipeline mode leaves the shared driver connection non-idle across interleaved ORM queries.
    saver.supports_pipeline = False
    config: Any = {"configurable": {"thread_id": case.id}, "recursion_limit": _MAX_GRAPH_STEPS}
    probe_graph = build_case_graph(saver, snapshot=collect_case_state(db, case, outbox_id), steps=[])
    prior = probe_graph.get_state(config)
    if prior.values.get("plant_id", plant_id) != plant_id:
        raise ValueError("Stored graph thread has a different plant scope")
    if prior.values.get("outbox_id") == outbox_id:
        return "already_checkpointed"

    # Decouple investigation tool calls and external LLM requests from long-lived DB transactions / advisory locks.
    detached_result = None
    has_uncommitted_writes = bool(db.new or db.dirty or db.deleted)
    if not has_uncommitted_writes:
        bind = db.get_bind()
        db.rollback()
        detached_result = perform_detached_investigation(
            bind, plant_id=plant_id, case_id=case_id, now_utc=started, allow_llm=allow_llm,
        )

    set_plant_scope(db, plant_id)
    db.execute(text("SET LOCAL statement_timeout = '3s'"))
    db.execute(text("SET LOCAL lock_timeout = '750ms'"))
    _acquire_xact_lock(db, "case_graph", case_id)
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if case is None:
        return "case_missing"

    stale_discarded = False
    if detached_result is not None:
        current_version = compute_case_version_token(db, plant_id=plant_id, case_id=case_id)
        if current_version != detached_result.case_version_token:
            stale_discarded = True
            fresh_det = investigate_case(db, plant_id=plant_id, case_id=case_id, now_utc=started)
            investigation = fresh_det.model_copy(
                update={
                    "investigation_limitations": list(
                        dict.fromkeys([
                            *fresh_det.investigation_limitations,
                            "Detached investigation discarded after concurrent case update; refreshed deterministically.",
                        ])
                    ),
                }
            )
        else:
            investigation = detached_result.report
    else:
        investigation = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=started, allow_llm=False)

    snapshot = collect_case_state(db, case, outbox_id)
    snapshot["investigation"] = investigation.model_dump(mode="json")
    steps: list[tuple[str, datetime, datetime]] = []
    step_details: dict[str, dict[str, Any]] = {}
    connection = db.connection().connection.driver_connection
    if connection is None:
        raise RuntimeError("Missing underlying PostgreSQL driver connection for case graph checkpointing")
    saver = PostgresSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
    saver.supports_pipeline = False
    graph = build_case_graph(saver, snapshot=snapshot, steps=steps, db=db, step_details=step_details)
    prior = graph.get_state(config)
    if prior.values.get("plant_id", plant_id) != plant_id:
        raise ValueError("Stored graph thread has a different plant scope")
    if prior.values.get("outbox_id") == outbox_id:
        return "already_checkpointed"

    result = graph.invoke(Command(resume=True) if prior.next else snapshot, config, durability="sync")
    if stale_discarded and "investigate" in step_details:
        step_details["investigate"]["stale_investigation_discarded"] = True
    if "investigate" in step_details:
        step_details["investigate"]["tools_selected"] = list(investigation.tools_selected)
    interrupted = bool(result.get("__interrupt__"))
    outcome = "awaiting_human_approval" if interrupted else str(result.get("outcome") or "operator_review")
    partial = interrupted or bool(result.get("missing_evidence")) or bool(result.get("truncated")) or investigation.truncated
    run = record_agent_run(
        db, plant_id=plant_id, case_id=case.id, agent_name=f"CaseGraph/v{_VERSION}",
        trigger_kind="case_graph_checkpoint", started_at_utc=started, ended_at_utc=utcnow(),
        status="partial" if partial else "succeeded", evidence_ids=snapshot["evidence_ids"],
        retry_or_fallback_outcome=outcome,
        summary=(
            f"Checkpointed case graph for outbox event {outbox_id}"
            + (" (stale detached investigation discarded)." if stale_discarded else ".")
        ),
    )
    run.investigation_report = snapshot["investigation"]

    max_existing_seq = db.scalar(
        select(func.coalesce(func.max(AgentRunStep.step_seq), 0)).where(AgentRunStep.case_id == case.id)
    ) or 0
    for idx, (node, node_start, node_end) in enumerate(steps, start=1):
        step_status = "partial" if node == "await_approval" else "succeeded"
        latency_ms = max(0.0, (node_end - node_start).total_seconds() * 1000.0)
        node_detail = {"outbox_id": outbox_id, "outcome": outcome, **step_details.get(node, {})}
        db.add(
            AgentRunStep(
                id=str(uuid.uuid4()),
                plant_id=plant_id,
                case_id=case.id,
                run_id=run.id,
                node_name=node,
                step_seq=int(max_existing_seq) + idx,
                status=step_status,
                tool_calls_count=2 if node == "investigate" else 0,
                tokens_used=0,
                latency_ms=round(latency_ms, 3),
                summary=f"Executed graph node {node} (outbox={outbox_id}).",
                details=node_detail,
                is_synthetic=case.is_synthetic,
                started_at_utc=node_start,
                ended_at_utc=node_end,
            )
        )
        record_agent_run(
            db, plant_id=plant_id, case_id=case.id, parent_run_id=run.id,
            agent_name=f"CaseGraph/{node}", trigger_kind="case_graph_node",
            started_at_utc=node_start, ended_at_utc=node_end,
            status=step_status,
            summary=f"Executed graph node {node}.",
        )
    return outcome
