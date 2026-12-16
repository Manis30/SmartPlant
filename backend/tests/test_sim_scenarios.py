"""Executable evaluation tests for SmartPlant synthetic scenarios S01–S18 (offline & API end-to-end)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import RuleThreshold
from app.seed.seeder import reset_runtime_state, seed_plant_data
from sim.metrics import compute_suite_metrics
from sim.replay import evaluate_offline_scenario, replay_scenario_api
from sim.scenarios import scenarios_for_suite


@pytest.fixture()
def sim_client(worker_sessions):
    with worker_sessions() as db:
        seed_plant_data(db)
        for plant_id in ("PL-01", "PL-02", "PL-03"):
            reset_runtime_state(db, plant_id)
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 3.0
        db.commit()
    with TestClient(app) as c:
        yield c


def test_offline_smoke_and_full_suites_execute_all_18_scenarios() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    smoke = scenarios_for_suite("smoke")
    assert [s.code for s in smoke] == ["S01", "S05", "S11", "S14", "S18"]

    full = scenarios_for_suite("full")
    assert len(full) == 18

    evaluated = []
    for scenario in full:
        res = evaluate_offline_scenario(scenario.code, seed=20261215, now_utc=now)
        assert res["evaluation_mode"] == "offline_deterministic"
        assert res["status"] == "passed", f"{scenario.code} failed: {res}"
        evaluated.append({"code": scenario.code, "evaluation_mode": res["evaluation_mode"], "execution_status": res["status"], "result": res})

    metrics = compute_suite_metrics(evaluated)
    assert metrics["executed_scenarios"] == 18
    assert metrics["passed_scenarios"] == 18
    assert metrics["failed_scenarios"] == 0
    assert metrics["detector_recall_measured"] == 1.0


@pytest.mark.parametrize("code", ["S01", "S05", "S11", "S14", "S15", "S16", "S17", "S18"])
def test_api_end_to_end_key_scenarios(sim_client: TestClient, code: str) -> None:
    start = datetime.now(timezone.utc) - timedelta(seconds=10)
    res = replay_scenario_api(
        sim_client,  # type: ignore[arg-type]
        code,
        seed=20261215,
        run_id=uuid4(),
        start=start,
        queued=False,
    )
    assert res["evaluation_mode"] == "api_end_to_end"
    assert res["status"] == "passed", f"{code} API evaluation failed: {res}"


def test_s14_full_four_domain_lifecycle_worker_crash_and_recovery(sim_client: TestClient, worker_sessions) -> None:
    """Exercise full S14 4-domain lifecycle: ingest -> correlate -> graph -> approve -> crash-safe execute -> verify -> ledger -> learn."""
    from sqlalchemy import select

    from app.agentic.case_graph import run_case_graph
    from app.agentic.executor import execute_authorized_action
    from app.agentic.safety_critic import build_execution_authorization
    from app.core.security import ActorContext
    from app.core.time_utils import utcnow
    from app.models import (
        ActionTrackRecord,
        AgentRunStep,
        ApprovalRecord,
        AuditEvent,
        IncidentCase,
        RuleThreshold,
        WorkAction,
    )
    from app.services.impact_ledger import recalculate_case_impact_ledger
    from sim.replay import _post_event, _snapshot, _source_ids, build_s14

    with worker_sessions() as db:
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "agentic_runtime"))
        if rt is None:
            db.add(RuleThreshold(plant_id="PL-01", key="agentic_runtime", category="agentic", value_num=1.0))
        else:
            rt.value_num = 1.0
        db.commit()

    start = datetime.now(timezone.utc) - timedelta(seconds=20)
    run_id = uuid4()
    events = build_s14(seed=20261215, run_id=run_id, start=start)
    results = [_post_event(sim_client, event, queued=False) for event in events]  # type: ignore[arg-type]
    assert all(status in {200, 202} and cid for status, cid, _ in results)
    case_ids = {cid for _, cid, _ in results if cid is not None}
    assert len(case_ids) == 1
    case_id = next(iter(case_ids))
    sources = _source_ids(sim_client, events, results)  # type: ignore[arg-type]
    assert all(len(ids) == 1 for ids in sources.values()), sources
    snap = _snapshot(sim_client, {case_id})[case_id]  # type: ignore[arg-type]
    domains = {str(d).lower() for d in snap.get("domains_involved", [])}
    assert {"utilities", "energy", "workforce", "ehs"}.issubset(domains)

    # Worker executes checkpointed graph up to await_approval interrupt
    with worker_sessions() as wdb:
        outcome1 = run_case_graph(wdb, plant_id="PL-01", case_id=case_id, outbox_id=14001)
        wdb.commit()
        assert outcome1 == "awaiting_human_approval"
        # Crash / retry on identical outbox event is checkpoint-idempotent
        assert run_case_graph(wdb, plant_id="PL-01", case_id=case_id, outbox_id=14001) == "already_checkpointed"

        steps1 = wdb.scalars(
            select(AgentRunStep).where(AgentRunStep.case_id == case_id).order_by(AgentRunStep.step_seq)
        ).all()
        assert [s.node_name for s in steps1] == [
            "ingest_correlate", "investigate", "propose", "optimize", "critique", "rank", "route", "await_approval",
        ]
        assert steps1[1].details.get("tools_selected")

        pending_approvals = wdb.scalars(
            select(ApprovalRecord).where(ApprovalRecord.case_id == case_id, ApprovalRecord.status == "Pending")
        ).all()
        assert pending_approvals

    # Approve each pending restricted approval through real FastAPI API
    for appr_row in pending_approvals:
        role_hdr = (appr_row.required_roles or ["Plant Manager"])[0]
        app_resp = sim_client.post(
            f"/api/v1/cases/{case_id}/approve",
            headers={"X-Plant-Id": "PL-01", "X-Demo-Role": role_hdr},
            json={"decision": "approve", "approval_id": appr_row.id, "comment": "S14 authorized approval"},
        )
        assert app_resp.status_code == 200, app_resp.text

    # Authorized execution + crash-retry idempotency through Unified Executor
    with worker_sessions() as wdb:
        case = wdb.get(IncidentCase, case_id)
        assert case is not None
        assigned = wdb.scalar(
            select(WorkAction).where(WorkAction.case_id == case_id, WorkAction.status == "Assigned").limit(1)
        )
        assert assigned is not None
        actor = ActorContext(assigned.owner_role, assigned.owner_name, "PL-01", True)
        now = utcnow()
        auth = build_execution_authorization(wdb, case=case, action=assigned, actor=actor, now_utc=now)
        res1 = execute_authorized_action(wdb, case=case, action=assigned, actor=actor, now_utc=now, authorization=auth)
        res2 = execute_authorized_action(wdb, case=case, action=assigned, actor=actor, now_utc=now, authorization=auth)
        assert res1["executed"] is True
        assert res2["executed"] is False and res2["idempotent_replay"] is True
        exec_audits = wdb.scalars(
            select(AuditEvent).where(AuditEvent.case_id == case_id, AuditEvent.kind == "execution_authorized_executed")
        ).all()
        assert len(exec_audits) >= 1

        # Resume graph cleanly after approval -> execute -> verify -> close_or_reopen -> learn
        wdb.commit()
        outcome2 = run_case_graph(wdb, plant_id="PL-01", case_id=case_id, outbox_id=14002)
        wdb.commit()
        assert outcome2 in {"observing_existing_actions", "awaiting_verification", "operator_review"}
        steps_all = wdb.scalars(
            select(AgentRunStep).where(AgentRunStep.case_id == case_id).order_by(AgentRunStep.step_seq)
        ).all()
        assert "learn" in [s.node_name for s in steps_all]
        assert wdb.scalar(select(ActionTrackRecord).where(ActionTrackRecord.plant_id == "PL-01")) is not None

        ledger_entries = recalculate_case_impact_ledger(wdb, case=case, now_utc=now)
        assert ledger_entries
        wdb.commit()

    ledger_resp = sim_client.get(
        f"/api/v1/cases/{case_id}/impact-ledger",
        headers={"X-Plant-Id": "PL-01", "X-Demo-Role": "Plant Manager"},
    )
    assert ledger_resp.status_code == 200
    assert ledger_resp.json()["impact_ledger"]
