from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.agentic.case_graph import CaseGraphState, build_case_graph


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
