"""Checkpointed advisory 12-stage case graph. Authoritative operations stay in existing services."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, TypedDict

from sqlalchemy import case as sql_case, func, select, text
from sqlalchemy.orm import Session

from app.agentic.investigator import investigate_case_bounded
from app.core.time_utils import utcnow
from app.db.session import set_plant_scope
from app.models import (
    AgentRunStep,
    ApprovalRecord,
    AuditEvent,
    EvidenceRef,
    IncidentCase,
    SourceEvent,
    VerificationRecord,
    WorkAction,
)
from app.services.agent_observability import record_agent_run
from app.services.recovery_coordinator import _acquire_xact_lock

_VERSION = "2"
_LIMIT = 24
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
    execution_results: list[dict[str, str]]
    verification_results: list[dict[str, str]]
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
    approvals = db.scalars(select(ApprovalRecord).where(
        ApprovalRecord.case_id == case.id,
    ).order_by(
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
        "step_count": 0,
        "errors": [],
        "truncated": any(len(items) > _LIMIT for items in (sources, evidence, approvals, actions, checks)),
    }


def build_case_graph(checkpointer, *, snapshot: CaseGraphState, steps: list[tuple[str, datetime, datetime]]):
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import interrupt

    def ingest_correlate(_state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("ingest_correlate", started, utcnow()))
        return {**snapshot, "step_count": len(steps)}

    def investigate(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        missing = []
        if not state.get("source_event_ids"):
            missing.append("no_accepted_source_event")
        if not state.get("evidence_ids"):
            missing.append("no_good_quality_case_evidence")
        if not state.get("ranked_plan_id"):
            missing.append("no_available_ranked_plan")
        missing.extend(state.get("investigation", {}).get("missing_evidence", []))
        steps.append(("investigate", started, utcnow()))
        return {
            **state,
            "missing_evidence": list(dict.fromkeys(missing)),
            "outcome": "under_review",
            "step_count": len(steps),
        }

    def propose(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("propose", started, utcnow()))
        return {"step_count": len(steps)}

    def optimize(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("optimize", started, utcnow()))
        return {"step_count": len(steps)}

    def critique(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("critique", started, utcnow()))
        return {"step_count": len(steps)}

    def rank(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("rank", started, utcnow()))
        return {"step_count": len(steps)}

    def route(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("route", started, utcnow()))
        return {"step_count": len(steps)}

    def choose_route(state: CaseGraphState) -> str:
        return (
            "await_approval" if state.get("case_status") != "Closed"
            and any(row["status"] == "Pending" for row in state.get("approval_state", []))
            else "execute"
        )

    def await_approval(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("await_approval", started, utcnow()))
        interrupt({"reason": "await_authenticated_approval", "case_id": state["case_id"],
                   "approval_ids": [row["id"] for row in state["approval_state"] if row["status"] == "Pending"]})
        # Resume is only a wake-up. ingest_correlate refreshes authoritative DB state.
        return {}

    def execute(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("execute", started, utcnow()))
        return {"step_count": len(steps)}

    def verify(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("verify", started, utcnow()))
        return {"step_count": len(steps)}

    def close_or_reopen(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        outcome = (
            "case_closed" if state.get("case_status") == "Closed"
            else "observing_existing_actions" if state.get("execution_results")
            else "operator_review"
        )
        steps.append(("close_or_reopen", started, utcnow()))
        return {"outcome": outcome, "step_count": len(steps)}

    def learn(state: CaseGraphState) -> CaseGraphState:
        started = utcnow()
        steps.append(("learn", started, utcnow()))
        return {"step_count": len(steps)}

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


def run_case_graph(db: Session, *, plant_id: str, case_id: str, outbox_id: int) -> str:
    from langgraph.checkpoint.postgres import PostgresSaver
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.types import Command

    from app.agentic.scheduling import graph_enabled

    started = utcnow()
    set_plant_scope(db, plant_id)
    db.execute(text("SET LOCAL statement_timeout = '3s'"))
    db.execute(text("SET LOCAL lock_timeout = '750ms'"))
    if not graph_enabled(db, plant_id):
        return "disabled"
    if db.scalar(text("SELECT current_user")) != "smartplant_worker":
        raise RuntimeError("Case graph requires the dedicated PostgreSQL worker role")
    _acquire_xact_lock(db, "case_graph", case_id)
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if case is None:
        return "case_missing"
    snapshot = collect_case_state(db, case, outbox_id)
    investigation = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=started)
    snapshot["investigation"] = investigation.model_dump(mode="json")
    steps: list[tuple[str, datetime, datetime]] = []
    connection = db.connection().connection.driver_connection
    saver = PostgresSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
    graph = build_case_graph(saver, snapshot=snapshot, steps=steps)
    config = {"configurable": {"thread_id": case.id}, "recursion_limit": 20}
    prior = graph.get_state(config)
    if prior.values.get("plant_id", plant_id) != plant_id:
        raise ValueError("Stored graph thread has a different plant scope")
    if prior.values.get("outbox_id") == outbox_id:
        return "already_checkpointed"

    result = graph.invoke(Command(resume=True) if prior.next else snapshot, config, durability="sync")
    interrupted = bool(result.get("__interrupt__"))
    outcome = "awaiting_human_approval" if interrupted else str(result.get("outcome") or "operator_review")
    partial = interrupted or bool(result.get("missing_evidence")) or snapshot["truncated"] or investigation.truncated
    run = record_agent_run(
        db, plant_id=plant_id, case_id=case.id, agent_name=f"CaseGraph/v{_VERSION}",
        trigger_kind="case_graph_checkpoint", started_at_utc=started, ended_at_utc=utcnow(),
        status="partial" if partial else "succeeded", evidence_ids=snapshot["evidence_ids"],
        retry_or_fallback_outcome=outcome, summary=f"Checkpointed case graph for outbox event {outbox_id}.",
    )
    run.investigation_report = snapshot["investigation"]

    max_existing_seq = db.scalar(
        select(func.coalesce(func.max(AgentRunStep.step_seq), 0)).where(AgentRunStep.case_id == case.id)
    ) or 0
    for idx, (node, node_start, node_end) in enumerate(steps, start=1):
        step_status = "partial" if node == "await_approval" else "succeeded"
        latency_ms = max(0.0, (node_end - node_start).total_seconds() * 1000.0)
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
                summary=f"Observed graph node {node} (outbox={outbox_id}).",
                details={"outbox_id": outbox_id, "outcome": outcome},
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
            summary=f"Observed graph node {node}.",
        )
    return outcome
