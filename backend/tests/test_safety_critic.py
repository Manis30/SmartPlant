from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.agentic.safety_critic import _check_live_permit, _evidence_issues
from app.services.agents import workforce_agent

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_loto_required_by_asset_policy_even_if_action_claims_otherwise(monkeypatch):
    monkeypatch.setattr(workforce_agent, "asset_skill_requirement", lambda *_: ("Electrical", True))
    permit = SimpleNamespace(
        source_updated_at_utc=NOW - timedelta(seconds=10), line_id="LN-A",
        loto_state="released", loto_observed_at_utc=NOW - timedelta(seconds=10),
    )
    db = SimpleNamespace(scalars=lambda _: SimpleNamespace(all=lambda: [permit]))
    case = SimpleNamespace(id="case-1", plant_id="PL-01")
    action = SimpleNamespace(asset_id="AC-01", line_id="LN-A", requires_loto=False, due_utc=NOW + timedelta(minutes=10))
    issues = []
    def add(code, *_):
        issues.append(code)

    _check_live_permit(db, case, action, NOW, add)
    assert issues == ["loto_unverified"]
    permit.loto_state = "verified_applied"
    permit.loto_observed_at_utc = NOW - timedelta(seconds=301)
    issues.clear()
    _check_live_permit(db, case, action, NOW, add)
    assert issues == ["loto_unverified"]
    permit.loto_observed_at_utc = NOW - timedelta(seconds=30)
    issues.clear()
    _check_live_permit(db, case, action, NOW, add)
    assert issues == []


def test_execution_authorization_blocks_kill_switch_and_tampered_snapshot(worker_sessions):
    from uuid import uuid4
    from app.agentic.autonomy import set_kill_switch
    from app.agentic.safety_critic import ExecutionAuthorization, build_execution_authorization
    from app.core.security import ActorContext
    from app.models import ApprovalRecord, IncidentCase, WorkAction
    from app.seed.seeder import reset_runtime_state, seed_plant_data
    from app.services.recovery_coordinator import _action_plan_snapshot_hash

    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        case = IncidentCase(
            id=str(uuid4()), case_code="CASE-AUTH-1", plant_id="PL-01",
            title="Auth Test", primary_domain="utilities", domains_involved=["utilities"],
            affected_lines=["LN-A"], affected_assets=["AC-01"],
            status="Approved", opened_at_utc=NOW, is_synthetic=True,
        )
        db.add(case)
        db.flush()
        action = WorkAction(
            id=str(uuid4()), action_code=f"ACT-{uuid4().hex[:8]}", case_id=case.id,
            domain="utilities", action_kind="ut_restore", title="Isolate AC-01",
            description="Synthetic", asset_id="AC-01", line_id="LN-A",
            owner_role="Production Line Supervisor", owner_name="Lead",
            requires_approval=True, restricted_action_type="equipment_isolation",
            status="Assigned", created_at_utc=NOW, is_synthetic=True,
        )
        db.add(action)
        db.flush()
        appr = ApprovalRecord(
            id=str(uuid4()), case_id=case.id, action_id=action.id, plan_version=1, level=1,
            action_scope="AC-01", restricted_action_type="equipment_isolation",
            required_roles=["Production Line Supervisor"], status="Approved",
            plan_snapshot_hash=_action_plan_snapshot_hash(action), policy_version=1,
            created_at_utc=NOW,
        )
        db.add(appr)
        db.commit()

        actor = ActorContext("Production Line Supervisor", "Test Lead", "PL-01", True)
        auth = build_execution_authorization(db, case=case, action=action, actor=actor, now_utc=NOW)
        assert isinstance(auth, ExecutionAuthorization)
        assert auth.safety_verdict == "feasible"
        assert auth.approval_status == "Approved"

        action.title = "Mutated after approval"
        try:
            build_execution_authorization(db, case=case, action=action, actor=actor, now_utc=NOW)
            raise AssertionError("Tampered action snapshot should fail closed")
        except ValueError as exc:
            assert "changed after approval" in str(exc)

        action.title = "Isolate AC-01"
        set_kill_switch(
            db, plant_id="PL-01", scope_type="domain", scope_value="utilities",
            halted=True, reason="Test halt", actor=ActorContext("Plant Manager", "Admin", "PL-01", True),
        )
        db.commit()
        try:
            build_execution_authorization(db, case=case, action=action, actor=actor, now_utc=NOW)
            raise AssertionError("Kill switch must halt execution authorization")
        except ValueError as exc:
            assert "kill switch" in str(exc).lower()
        set_kill_switch(
            db, plant_id="PL-01", scope_type="domain", scope_value="utilities",
            halted=False, reason="Restore", actor=ActorContext("Plant Manager", "Admin", "PL-01", True),
        )
        db.commit()


def test_uncited_foreign_evidence_is_blocked(monkeypatch):
    from app.agentic import safety_critic

    monkeypatch.setattr(safety_critic, "get_threshold_map", lambda *_: {
        "recovery_rank_max_evidence_age_seconds": SimpleNamespace(value_num=60),
    })
    db = SimpleNamespace(scalars=lambda _: iter([]))
    case = SimpleNamespace(id="case-1", plant_id="PL-01", is_synthetic=False)
    issues = _evidence_issues(db, case, ["EVD-other-plant"], NOW)
    assert [(issue.code, issue.severity) for issue in issues] == [("evidence_scope_unverified", "block")]
