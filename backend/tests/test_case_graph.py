from datetime import timedelta
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import select

from app.agentic.case_graph import CaseGraphState, build_case_graph, run_case_graph
from app.core.time_utils import utcnow
from app.models import AgentRunStep, ApprovalRecord, IncidentCase, RuleThreshold, SourceEvent, WorkAction
from app.seed.seeder import reset_runtime_state, seed_plant_data


def test_resume_only_observes_current_authoritative_approval():
    snapshot: CaseGraphState = {
        "case_id": "case-1", "plant_id": "PL-01", "case_status": "Pending Approval",
        "approval_state": [{"id": "a1", "status": "Pending"}], "outbox_id": 10,
        "evidence_ids": ["EVD-1"], "source_event_ids": ["source-1"], "ranked_plan_id": "plan-1",
    }
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": "case-1"}, "recursion_limit": 20}
    first = build_case_graph(saver, snapshot=snapshot, steps=[]).invoke(snapshot, config, durability="sync")
    assert first["__interrupt__"]

    snapshot = {**snapshot, "outbox_id": 11}
    second = build_case_graph(saver, snapshot=snapshot, steps=[]).invoke(
        Command(resume={"approval": "Approved"}), config, durability="sync",
    )
    assert second["__interrupt__"]
    assert second["approval_state"] == [{"id": "a1", "status": "Pending"}]

    steps = []
    snapshot = {
        **snapshot, "outbox_id": 12, "case_status": "Approved",
        "approval_state": [{"id": "a1", "status": "Approved"}],
        "execution_results": [{"id": "work-1", "status": "Assigned"}],
    }
    graph = build_case_graph(saver, snapshot=snapshot, steps=steps)
    final = graph.invoke(Command(resume=True), config, durability="sync")
    assert not graph.get_state(config).next
    assert final["execution_results"] == [{"id": "work-1", "status": "Assigned"}]
    assert final["outcome"] == "observing_existing_actions"
    assert final["outbox_id"] == 12


def test_postgres_case_graph_executes_real_nodes_and_resumes_idempotently(worker_sessions):
    now = utcnow()
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        flag = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "agentic_runtime"))
        if flag is None:
            db.add(RuleThreshold(plant_id="PL-01", key="agentic_runtime", category="agentic", value_num=1.0))
        else:
            flag.value_num = 1.0
        case = IncidentCase(
            id=str(uuid4()),
            case_code="CASE-GRAPH-1",
            plant_id="PL-01",
            title="Synthetic Graph Test",
            primary_domain="utilities",
            domains_involved=["utilities"],
            affected_lines=["LN-A"],
            affected_assets=["AC-01"],
            status="Pending Approval",
            opened_at_utc=now - timedelta(minutes=2),
            is_synthetic=True,
        )
        db.add(case)
        db.flush()
        src = SourceEvent(
            id=str(uuid4()),
            plant_id="PL-01",
            source_domain="utilities",
            event_type="UTILITY_ANOMALY",
            asset_id="AC-01",
            case_id=case.id,
            idempotency_key=f"cg-src-{uuid4()}",
            occurred_at_utc=now - timedelta(minutes=1),
            received_at_utc=now - timedelta(minutes=1),
            dedupe_status="accepted",
            quality_status="good",
            is_synthetic=True,
        )
        action = WorkAction(
            id=str(uuid4()),
            action_code=f"ACT-{uuid4().hex[:8]}",
            case_id=case.id,
            domain="utilities",
            action_kind="ut_restore",
            title="Inspect AC-01 isolation",
            description="Synthetic inspect",
            asset_id="AC-01",
            line_id="LN-A",
            owner_role="Production Line Supervisor",
            owner_name="Test Owner",
            requires_approval=True,
            restricted_action_type="equipment_isolation",
            status="Pending Approval",
            created_at_utc=now,
            is_synthetic=True,
        )
        appr = ApprovalRecord(
            id=str(uuid4()),
            case_id=case.id,
            action_id=action.id,
            plan_version=1,
            level=1,
            action_scope="AC-01",
            restricted_action_type="equipment_isolation",
            required_roles=["Production Line Supervisor"],
            status="Pending",
            created_at_utc=now,
        )
        db.add_all([src, action])
        db.flush()
        db.add(appr)
        db.commit()

        outcome1 = run_case_graph(db, plant_id="PL-01", case_id=case.id, outbox_id=9001)
        db.commit()
        assert outcome1 == "awaiting_human_approval"
        assert run_case_graph(db, plant_id="PL-01", case_id=case.id, outbox_id=9001) == "already_checkpointed"

        steps1 = db.scalars(select(AgentRunStep).where(AgentRunStep.case_id == case.id).order_by(AgentRunStep.step_seq)).all()
        assert [s.node_name for s in steps1] == [
            "ingest_correlate", "investigate", "propose", "optimize", "critique", "rank", "route", "await_approval",
        ]
        assert steps1[4].details.get("verdicts_evaluated") is not None
        assert steps1[6].details.get("requires_approval") is True

        appr.status = "Approved"
        action.status = "Assigned"
        case.status = "Approved"
        db.commit()

        outcome2 = run_case_graph(db, plant_id="PL-01", case_id=case.id, outbox_id=9002)
        db.commit()
        assert outcome2 == "observing_existing_actions"
        steps2 = db.scalars(select(AgentRunStep).where(AgentRunStep.case_id == case.id).order_by(AgentRunStep.step_seq)).all()
        assert "learn" in [s.node_name for s in steps2]
