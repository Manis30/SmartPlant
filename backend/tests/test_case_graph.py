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
        # Dynamic domain-driven tool selection (utilities/asset case selects asset telemetry + maintenance + production context)
        tools_used = steps1[1].details.get("tools_selected") or []
        assert "get_case" in tools_used
        assert "query_telemetry" in tools_used
        assert "get_maintenance_history" in tools_used
        assert len(tools_used) <= 8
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


def test_detached_investigation_selects_domain_tools_and_discards_stale_results(worker_sessions, monkeypatch):
    from uuid import uuid4

    from app.agentic.case_graph import run_case_graph
    from app.agentic.investigator import select_investigation_tool_plan
    from app.core.time_utils import utcnow
    from app.llm.gateway import llm_gateway
    from app.llm.providers.json_fallback import JsonValidationResult
    from app.models import AgentRunStep, EvidenceRef, IncidentCase, RuleThreshold
    from app.seed.seeder import reset_runtime_state, seed_plant_data

    now = utcnow()
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        flag = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "agentic_runtime"))
        if flag is None:
            db.add(RuleThreshold(plant_id="PL-01", key="agentic_runtime", category="agentic", value_num=1.0))
        else:
            flag.value_num = 1.0

        wf_case = IncidentCase(
            id=str(uuid4()), case_code="CASE-WF-1", plant_id="PL-01",
            title="Shift coverage risk on LN-A", primary_domain="workforce",
            domains_involved=["workforce"], affected_lines=["LN-A"], affected_assets=[],
            status="Case Opened", opened_at_utc=now, is_synthetic=True,
        )
        ut_case = IncidentCase(
            id=str(uuid4()), case_code="CASE-UT-1", plant_id="PL-01",
            title="Compressor pressure drop", primary_domain="utilities",
            domains_involved=["utilities"], affected_lines=["LN-A"], affected_assets=["AC-01"],
            status="Case Opened", opened_at_utc=now, is_synthetic=True,
        )
        db.add_all([wf_case, ut_case])
        db.flush()

        wf_tools = [t for t, _ in select_investigation_tool_plan(db, plant_id="PL-01", case=wf_case)]
        ut_tools = [t for t, _ in select_investigation_tool_plan(db, plant_id="PL-01", case=ut_case)]
        assert "get_roster_coverage" in wf_tools
        assert "get_certifications" in wf_tools
        assert "get_maintenance_history" not in wf_tools
        assert "query_telemetry" in ut_tools
        assert "get_maintenance_history" in ut_tools
        assert len(wf_tools) <= 8 and len(ut_tools) <= 8

        ev1 = EvidenceRef(
            id=str(uuid4()), evidence_code="EV-DET-1", case_id=ut_case.id,
            evidence_type="SENSOR", source="telemetry",
            description="Good sensor pressure reading", quality_flag="good",
            captured_at_utc=now, is_synthetic=True,
        )
        db.add(ev1)
        db.commit()

        # Simulate concurrent evidence update during external LLM HTTP wait (impossible if DB lock were held)
        def _fake_structured_json(**kwargs):
            with worker_sessions() as concurrent_db:
                concurrent_db.add(
                    EvidenceRef(
                        id=str(uuid4()), evidence_code="EV-DET-2", case_id=ut_case.id,
                        evidence_type="SENSOR", source="telemetry",
                        description="Concurrent arrival during external LLM call", quality_flag="good",
                        captured_at_utc=now, is_synthetic=True,
                    )
                )
                concurrent_db.commit()
            model = kwargs["fallback_factory"]().model_copy(update={"summary": "Stale LLM summary from before EV-DET-2."})
            return JsonValidationResult(model=model, fallback_used=False, repaired=False)

        monkeypatch.setattr(llm_gateway, "structured_json", _fake_structured_json)
        run_case_graph(db, plant_id="PL-01", case_id=ut_case.id, outbox_id=9101, allow_llm=True)
        db.commit()

        inv_step = db.scalar(
            select(AgentRunStep).where(AgentRunStep.case_id == ut_case.id, AgentRunStep.node_name == "investigate")
        )
        assert inv_step is not None
        assert inv_step.details.get("stale_investigation_discarded") is True


def test_case_graph_independent_checkers_reject_corrupted_solver_outputs(worker_sessions):
    from uuid import uuid4

    from app.agentic.case_graph import run_case_graph
    from app.core.time_utils import utcnow
    from app.models import AuditEvent, IncidentCase, RuleThreshold
    from app.optimization.maintenance import MaintenanceProblem, MaintenanceTask, Window
    from app.optimization.shift_cover import ShiftCoverProblem, StaffingCandidate, StaffingDemand
    from app.seed.seeder import reset_runtime_state, seed_plant_data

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
            id=str(uuid4()), case_code="CASE-OPT-1", plant_id="PL-01",
            title="Corrupted Solver Verification", primary_domain="workforce",
            domains_involved=["workforce", "utilities"], affected_lines=["LN-A"],
            affected_assets=["AC-01"], status="Case Opened", opened_at_utc=now, is_synthetic=True,
            recommendations=[
                {
                    "id": "rec-wf-1", "domain": "workforce", "title": "Corrupted shift cover",
                    "reason": "Synthetic test shift cover option", "confidence": 0.6,
                    "expected_benefit": "Fill D1 slot", "risks_constraints": "Subject to vendor cap",
                    "owner_role": "Workforce Coordinator", "owner_name": "HR Lead",
                    "deadline_utc": (now + timedelta(minutes=30)).isoformat(),
                    "approval_required": True, "restricted_action_type": "reassignment",
                    "evidence": ["EV-WF-1"],
                },
                {
                    "id": "rec-ut-1", "domain": "utilities", "title": "Corrupted maintenance",
                    "reason": "Synthetic test maintenance window option", "confidence": 0.6,
                    "expected_benefit": "Schedule AC-01 repair", "risks_constraints": "Subject to permit window",
                    "owner_role": "Production Line Supervisor", "owner_name": "Line Lead",
                    "deadline_utc": (now + timedelta(minutes=30)).isoformat(),
                    "approval_required": True, "restricted_action_type": "equipment_isolation",
                    "evidence": ["EV-UT-1"],
                },
            ],
        )
        db.add(case)
        db.flush()

        sc_prob = ShiftCoverProblem(
            demands=[StaffingDemand(demand_id="D1", headcount=1, minutes=60)],
            candidates=[StaffingCandidate(
                employee_id="E1", demand_id="D1", assignable_minutes=60, weekly_off=False,
                requires_approval=True, overtime_cost_minor=0, vendor_cost_minor=10, recent_overtime_minutes=0, vendor_id="V1",
            )],
            vendor_caps={"V1": 0},  # Cap 0 -> vendor assignment is corrupted
        )
        m_prob = MaintenanceProblem(
            tasks=[MaintenanceTask(
                task_id="T1", duration_slots=1, ready_slot=0, due_slot=3,
                production_windows=[Window(start=0, end=3)],
                crew_windows=[Window(start=0, end=3)],
                permit_windows=[Window(start=0, end=1)],  # Permit ends at slot 1
                resources=["crew:A", "AC-01"], prerequisites=[], delay_cost_minor_per_slot=1,
            )],
            production_loss_minor_by_slot=[0, 0, 0], energy_penalty_minor_by_slot=[0, 0, 0],
        )
        db.add_all([
            AuditEvent(
                plant_id="PL-01", case_id=case.id, actor_role="Plant Manager", actor_name="Sim",
                kind="shift_cover_scenario_evaluated", message="Corrupted shift cover output",
                details={
                    "inputs": sc_prob.model_dump(mode="json"),
                    "result": {
                        "status": "optimal",
                        "assignments": [sc_prob.candidates[0].model_dump(mode="json")],  # Violates V1 cap=0
                    },
                },
                created_at_utc=now,
                event_hash=f"corrupt-sc-{uuid4().hex}",
            ),
            AuditEvent(
                plant_id="PL-01", case_id=case.id, actor_role="Plant Manager", actor_name="Sim",
                kind="maintenance_window_scenario_evaluated", message="Corrupted maintenance output",
                details={
                    "inputs": m_prob.model_dump(mode="json"),
                    "result": {
                        "status": "optimal",
                        "assignments": [{"task_id": "T1", "start_slot": 1, "end_slot": 2}],  # Violates permit_windows (ends at 1)
                    },
                },
                created_at_utc=now,
                event_hash=f"corrupt-maint-{uuid4().hex}",
            ),
        ])
        db.commit()

        run_case_graph(db, plant_id="PL-01", case_id=case.id, outbox_id=9201)
        db.commit()
        critique_step = db.scalar(
            select(AgentRunStep).where(AgentRunStep.case_id == case.id, AgentRunStep.node_name == "critique")
        )
        assert critique_step is not None
        assert critique_step.details.get("non_feasible_count") == 2
