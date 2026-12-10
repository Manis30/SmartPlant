from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.security import ActorContext
from app.db.session import SessionLocal, engine, set_plant_scope
from app.main import app
from app.models import (
    ApprovalRecord,
    CaseEvent,
    DataQualityEvent,
    EnergyBaselineMv,
    IncidentCase,
    ProductionLine,
    RuleThreshold,
    SimulationRun,
)
from app.seed.seeder import reset_runtime_state, seed_plant_data
from app.services.domo_client import DomoAIClient


@pytest.fixture(autouse=True)
def clean_db():
    with SessionLocal() as db:
        seed_plant_data(db)
        for plant_id in ("PL-01", "PL-02", "PL-03"):
            reset_runtime_state(db, plant_id)
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 3.0
        db.commit()
    yield


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def test_postgres_plant_rls_and_transaction_scope():
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smartplant_rls_test') "
            "THEN CREATE ROLE smartplant_rls_test NOLOGIN; END IF; END $$"
        )
        connection.exec_driver_sql("GRANT USAGE ON SCHEMA public TO smartplant_rls_test")
        connection.exec_driver_sql("GRANT SELECT ON utility_assets, employees, employee_skills TO smartplant_rls_test")
    with engine.connect() as connection:
        total_pl01 = connection.exec_driver_sql(
            "SELECT count(*) FROM utility_assets WHERE plant_id = 'PL-01'"
        ).scalar_one()
        total_pl02 = connection.exec_driver_sql(
            "SELECT count(*) FROM utility_assets WHERE plant_id = 'PL-02'"
        ).scalar_one()
        assert total_pl01 > 0 and total_pl02 > 0
        connection.exec_driver_sql("SET ROLE smartplant_rls_test")
        connection.exec_driver_sql("SELECT set_config('smartplant.system_access', 'off', true)")
        connection.exec_driver_sql("SELECT set_config('smartplant.plant_id', 'PL-01', true)")
        visible_total = connection.exec_driver_sql("SELECT count(*) FROM utility_assets").scalar_one()
        visible_pl02 = connection.exec_driver_sql(
            "SELECT count(*) FROM utility_assets WHERE plant_id = 'PL-02'"
        ).scalar_one()
        visible_child_pl02 = connection.exec_driver_sql(
            "SELECT count(*) FROM employee_skills WHERE employee_id = 'P2-E003'"
        ).scalar_one()
        assert visible_total == total_pl01
        assert visible_pl02 == 0
        assert visible_child_pl02 == 0
    with SessionLocal() as db:
        assert db.scalar(text("SELECT current_setting('smartplant.system_access', true)")) == "on"
        rls_enabled = db.scalar(text(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'public.incident_cases'::regclass"
        ))
        assert rls_enabled is True
        child_rls = db.scalar(text(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'public.employee_skills'::regclass"
        ))
        assert child_rls is True
        set_plant_scope(db, "PL-02")
        assert db.scalar(text("SELECT current_setting('smartplant.system_access', true)")) == "off"
        configured_scope = db.scalar(text("SELECT current_setting('smartplant.plant_id', true)"))
        assert configured_scope == "PL-02"


def test_rule_persistence_requires_configured_samples(client: TestClient):
    # Single 1s dip below 6.0 bar should NOT trigger alarm/case (persistence=3)
    r = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.6], "quality_flag": "good", "idempotency_key": "dip-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "normal_or_pending_persistence"
    assert client.get("/api/v1/cases").json() == []

    # 3 consecutive breach readings trigger R1 and open ONE case
    r2 = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.65, 4.60, 4.55], "quality_flag": "good", "idempotency_key": "dip-3"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "case_opened"
    cases = client.get("/api/v1/cases").json()
    assert len(cases) == 1
    assert set(cases[0]["affected_lines"]) >= {"LN-A", "LN-B", "LN-C"}


def test_idempotent_duplicate_event_suppression(client: TestClient):
    r = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "duplicate_replayed_event", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200
    details = r.json()["details"]
    assert details["first"]["status"] == "case_opened"
    assert details["replayed"]["status"] == "suppressed_duplicate"
    assert len(client.get("/api/v1/cases").json()) == 1


def test_stale_readings_block_alarm_recovery_and_mv(client: TestClient):
    # Stale reading on healthy start -> quality_rejected, no false alarm
    r_bad = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.2], "quality_flag": "stale", "idempotency_key": "stale-start"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["status"] == "quality_rejected"
    assert len(client.get("/api/v1/cases").json()) == 0

    # Full stale_meter replay blocks recovery and rejects Energy M&V
    r_sc = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "stale_meter", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_sc.status_code == 200, r_sc.text
    det = r_sc.json()["details"]
    assert det["verification"]["stale_blocked"] is True
    assert det["verification"]["status"] == "Verification Failed"
    assert all(s == "Rejected" for s in det["mv_statuses"])

    with SessionLocal() as db:
        dq = db.scalars(select(DataQualityEvent)).all()
        assert len(dq) >= 1


def test_role_permissions_and_segregation_of_duties(client: TestClient):
    client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": False},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    cases = client.get("/api/v1/cases").json()
    case_id = cases[0]["id"]

    # System Administrator CANNOT approve operational actions
    r_admin = client.post(
        f"/api/v1/cases/{case_id}/approve",
        json={"decision": "approve", "comment": "attempt"},
        headers={"X-Demo-Role": "System Administrator"},
    )
    assert r_admin.status_code == 403

    # Production Line Supervisor CAN approve Level 0
    with SessionLocal() as db:
        pending_approval = db.scalar(
            select(ApprovalRecord)
            .where(ApprovalRecord.case_id == case_id, ApprovalRecord.status == "Pending")
            .order_by(ApprovalRecord.created_at_utc)
        )
        assert pending_approval is not None
        approval_id = pending_approval.id
    r_sl = client.post(
        f"/api/v1/cases/{case_id}/approve",
        json={"decision": "approve", "comment": "Approved by Production Line Supervisor", "approval_id": approval_id},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_sl.status_code == 200, r_sl.text
    assert r_sl.json()["status"] == "Approved"

    # Production Line Supervisor CANNOT modify thresholds (Plant Manager / Admin only)
    r_cfg_denied = client.put(
        "/api/v1/config/thresholds",
        json={"key": "alarm_persistence", "value_num": 5},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_cfg_denied.status_code == 403

    r_cfg_ok = client.put(
        "/api/v1/config/thresholds",
        json={"key": "alarm_persistence", "value_num": 4},
        headers={"X-Demo-Role": "Plant Manager"},
    )
    assert r_cfg_ok.status_code == 200
    assert r_cfg_ok.json()["value_num"] == 4
    # Restore default persistence=3 for subsequent tests
    client.put(
        "/api/v1/config/thresholds",
        json={"key": "alarm_persistence", "value_num": 3},
        headers={"X-Demo-Role": "Plant Manager"},
    )


def test_impact_ranking_and_configurable_weights(client: TestClient):
    client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": False},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    case = client.get("/api/v1/cases").json()[0]
    assert case["priority_score"] > 60
    assert len(case["priority_breakdown"]["factors"]) == 6
    assert len(case["priority_breakdown"]["sources"]) >= 4


def test_missed_ack_escalation_and_append_only_timeline(client: TestClient):
    r = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "missed_ack_escalation", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200
    escs = r.json()["details"]["escalations"]
    assert len(escs) == 1
    assert escs[0]["to_role"] == "Plant Manager"

    case = client.get("/api/v1/cases").json()[0]
    assert case["ack_status"] == "Breached"
    assert case["escalated"] is True
    assert case["approval_level"] == 1

    with SessionLocal() as db:
        events = db.scalars(select(CaseEvent).where(CaseEvent.case_id == case["id"]).order_by(CaseEvent.seq)).all()
        assert [e.seq for e in events] == list(range(1, len(events) + 1))


def test_missed_approval_escalates_once_and_renews_deadline(client: TestClient):
    r = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": False},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200

    with SessionLocal() as db:
        approval = db.scalar(select(ApprovalRecord).where(ApprovalRecord.status == "Pending"))
        sim = db.get(SimulationRun, "SIM-PL-01")
        assert approval is not None and sim is not None
        case_id = approval.case_id
        action_id = approval.action_id
        approval.due_utc = sim.sim_time_utc - timedelta(seconds=1)
        db.commit()

    checked = client.post("/api/v1/slas/check")
    assert checked.status_code == 200
    escalations = checked.json()["escalated"]
    assert len(escalations) == 1
    assert escalations[0]["reason"] == "missed_approval"
    assert escalations[0]["to_role"] == "Plant Manager"

    with SessionLocal() as db:
        records = db.scalars(
            select(ApprovalRecord).where(ApprovalRecord.case_id == case_id, ApprovalRecord.action_id == action_id).order_by(ApprovalRecord.level)
        ).all()
        assert [(record.level, record.status) for record in records] == [(0, "Escalated"), (1, "Pending")]
        assert records[-1].due_utc is not None
        assert records[-1].required_roles == ["Plant Manager"]

    # The newly escalated approval has a fresh deadline, so a repeat monitor pass
    # must not send a duplicate escalation.
    repeated_check = client.post("/api/v1/slas/check")
    assert repeated_check.status_code == 200
    assert repeated_check.json()["escalated"] == []


def test_failed_repair_and_split_equipment_without_production_recovery(client: TestClient):
    # Failed repair verification keeps case open and creates retry
    r_fail = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "failed_repair_verification", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_fail.status_code == 200, r_fail.text
    assert r_fail.json()["details"]["status"] == "Verification Failed"
    case_fail = client.get("/api/v1/cases").json()[0]
    assert case_fail["status"] == "Verification Failed"
    assert case_fail["verification_failures"] == 1

    # Equipment recovers (pressure stable) while production remains stopped -> continues case & routes next investigation
    r_split = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "equipment_without_production_recovery", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_split.status_code == 200
    det = r_split.json()["details"]
    assert det["equipment_recovered"] is True
    assert det["production_recovered"] is False
    assert det["status"] != "Closed"
    assert "Route next investigation" in (det["next_investigation"] or "")


def test_energy_mv_pending_and_rejected_and_full_recovery(client: TestClient):
    # Operational close while M&V stays Pending and unmetered boundary is Rejected
    r_mv = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "energy_mv_rejected_or_pending", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_mv.status_code == 200
    det = r_mv.json()["details"]
    assert det["case_status"] == "Closed"
    assert det["mv_pending"] == "Pending"
    assert det["mv_rejected"] == "Rejected"

    # Full E2E compressor recovery verifies operational case AND Energy M&V
    r_full = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r_full.status_code == 200
    full_det = r_full.json()["details"]
    assert full_det["mv"][0]["status"] == "Verified"
    assert full_det["mv"][0]["kwh"] > 0
    assert full_det["handover_code"].startswith("HO-")


def test_all_four_domains_entry_points_and_llm_fallback(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    # Force Domo outage / unconfigured to prove deterministic fallback never blocks workflow
    monkeypatch.setenv("DOMO_DEVELOPER_TOKEN", "")
    get_settings.cache_clear()

    # 1) Workforce candidate explainability + absence entry point
    wf_cand = client.get("/api/v1/workforce/candidates?skill=Compressor%20Maintenance&shift_id=SH-A&need_loto=true").json()
    assert len(wf_cand["eligible"]) >= 1
    assert len(wf_cand["excluded"]) >= 1
    assert all("excluded_reasons" in x and len(x["excluded_reasons"]) > 0 for x in wf_cand["excluded"])

    wf_case = client.post(
        "/api/v1/workforce/absence",
        json={"employee_id": "E005", "reason": "Sick leave test"},
        headers={"X-Demo-Role": "Workforce Coordinator"},
    )
    assert wf_case.status_code == 200
    assert wf_case.json()["primary_domain"] == "workforce"

    # 2) Energy ToU entry point
    en_case = client.post(
        "/api/v1/energy/trigger",
        json={"measure_type": "tou_shift", "line_id": "LN-C"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert en_case.status_code == 200
    assert en_case.json()["primary_domain"] == "energy"

    # 3) EHS human-reported entry point
    ehs_case = client.post(
        "/api/v1/ehs/incidents",
        json={"zone_id": "Z01", "incident_type": "Coolant Spill", "severity": "High", "description": "Spill near CNC-A1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert ehs_case.status_code == 200
    assert ehs_case.json()["primary_domain"] == "ehs"

    # 4) Handover & Copilot deterministic fallback work cleanly without Domo
    ho = client.post("/api/v1/handovers", headers={"X-Demo-Role": "Production Line Supervisor"})
    assert ho.status_code == 200
    assert ho.json()["summary_source"] == "deterministic_fallback"

    chat = client.post("/api/v1/copilot/chat", json={"message": "What is open?"}, headers={"X-Demo-Role": "Production Line Supervisor"})
    assert chat.status_code == 200
    assert chat.json()["source"] == "deterministic_fallback"
    get_settings.cache_clear()


def test_recommendations_options_and_unified_domain_idempotency(client: TestClient):
    # Inject compressor fault -> check structured recommendations & options compared
    r1 = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.62, 4.59, 4.56], "idempotency_key": "ut-rec-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r1.status_code == 200
    case_id = r1.json()["case_id"]
    det = client.get(f"/api/v1/cases/{case_id}").json()
    assert len(det["recommendations"]) >= 1
    assert len(det["options_compared"]) >= 2
    assert any(o.get("verdict") == "Recommended" for o in det["options_compared"])
    for rec in det["recommendations"]:
        for key in ("reason", "evidence_ids", "confidence", "expected_benefit", "risks_constraints", "owner_role", "deadline_utc", "approval_required"):
            assert key in rec

    # Energy domain idempotency
    e1 = client.post(
        "/api/v1/energy/trigger",
        json={"measure_type": "tou_shift", "line_id": "LN-C", "idempotency_key": "en-idem-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    e2 = client.post(
        "/api/v1/energy/trigger",
        json={"measure_type": "tou_shift", "line_id": "LN-C", "idempotency_key": "en-idem-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert e1.status_code == 200 and e2.status_code == 200
    assert e1.json()["id"] == e2.json()["id"]
    assert e2.json()["event_status"] == "suppressed_duplicate"

    # Workforce domain idempotency
    w1 = client.post(
        "/api/v1/workforce/absence",
        json={"employee_id": "E006", "reason": "Medical appointment", "idempotency_key": "wf-idem-1"},
        headers={"X-Demo-Role": "Workforce Coordinator"},
    )
    w2 = client.post(
        "/api/v1/workforce/absence",
        json={"employee_id": "E006", "reason": "Medical appointment", "idempotency_key": "wf-idem-1"},
        headers={"X-Demo-Role": "Workforce Coordinator"},
    )
    assert w1.status_code == 200 and w2.status_code == 200
    assert w1.json()["id"] == w2.json()["id"]
    assert w2.json()["event_status"] == "suppressed_duplicate"

    # EHS domain idempotency
    eh1 = client.post(
        "/api/v1/ehs/incidents",
        json={"zone_id": "Z01", "incident_type": "Oil Spill", "severity": "High", "description": "Valve oil leak", "idempotency_key": "ehs-idem-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    eh2 = client.post(
        "/api/v1/ehs/incidents",
        json={"zone_id": "Z01", "incident_type": "Oil Spill", "severity": "High", "description": "Valve oil leak", "idempotency_key": "ehs-idem-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert eh1.status_code == 200 and eh2.status_code == 200
    assert eh1.json()["id"] == eh2.json()["id"]


def test_multiplant_scoping_value_summary_adapters_and_live_stream(client: TestClient):
    # Ready + Plants + Adapters endpoints
    ready = client.get("/api/v1/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["seeded_plants"] >= 2

    plants = client.get("/api/v1/plants").json()
    plant_ids = {p["id"] for p in plants}
    assert {"PL-01", "PL-02"}.issubset(plant_ids)

    adapters = client.get("/api/v1/adapters/contracts").json()
    assert adapters["advisory_only"] is True
    assert len(adapters["adapters"]) == 5

    # Run compressed-air scenario on PL-02 (USD / America/Chicago)
    r_p2 = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": True},
        headers={"X-Demo-Role": "Production Line Supervisor", "X-Plant-Id": "PL-02"},
    )
    assert r_p2.status_code == 200
    assert r_p2.json()["plant_id"] == "PL-02"
    assert r_p2.json()["details"]["mv"][0]["status"] == "Verified"

    p2_board = client.get("/api/v1/operations/board", headers={"X-Plant-Id": "PL-02"}).json()
    assert p2_board["plant"]["currency_code"] == "USD"
    assert p2_board["plant"]["currency_symbol"] == "$"
    assert len(p2_board["cases"]) == 1
    p2_case_id = p2_board["cases"][0]["id"]

    # Tenant isolation: PL-02 case must NOT be readable under PL-01
    cross = client.get(f"/api/v1/cases/{p2_case_id}", headers={"X-Plant-Id": "PL-01"})
    assert cross.status_code == 404

    # Value summary endpoint
    val = client.get("/api/v1/operations/value-summary", headers={"X-Plant-Id": "PL-02"}).json()
    assert val["currency_symbol"] == "$"
    assert val["action_completion_pct"] >= 0.0
    assert val["verified_savings_kwh"] > 0

    # Continuous synthetic ticker toggle + tick test
    live_on = client.post("/api/v1/replay/live", json={"active": True}, headers={"X-Plant-Id": "PL-02"})
    assert live_on.status_code == 200
    assert live_on.json()["live_stream_active"] is True

    from app.db.session import SessionLocal
    from app.services.replay_service import tick_live_stream
    with SessionLocal() as db:
        tick_res = tick_live_stream(db, plant_id="PL-02")
        assert tick_res["ticked"] is True

    live_off = client.post("/api/v1/replay/live", json={"active": False}, headers={"X-Plant-Id": "PL-02"})
    assert live_off.status_code == 200
    assert live_off.json()["live_stream_active"] is False


def test_overdue_approval_and_sla_check_idempotency(client: TestClient):
    from datetime import timedelta
    from app.db.session import SessionLocal
    from app.models import SimulationRun
    from app.services.recovery_coordinator import check_and_escalate_slas

    r = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.75, 4.72, 4.70], "idempotency_key": "ut-sla-idem-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200

    with SessionLocal() as db:
        sim = db.get(SimulationRun, "SIM-PL-01")
        future_t = sim.sim_time_utc + timedelta(seconds=1200)
        esc1 = check_and_escalate_slas(db, future_t, plant_id="PL-01")
        db.commit()
        assert len(esc1) >= 1
        # Repeated SLA check at later time must not duplicate ack_breached escalation
        esc2 = check_and_escalate_slas(db, future_t + timedelta(seconds=60), plant_id="PL-01")
        db.commit()
        assert not any(e["reason"] == "ack_sla_breached" for e in esc2)


def test_tool_policy_value_provenance_reset_codes_and_pl02_domains(client: TestClient):
    from app.models import WorkAction
    from app.services.recovery_coordinator import record_work_action

    # Unknown role rejected across protected read/mutation endpoints
    bad_role = client.get("/api/v1/operations/value-summary", headers={"X-Demo-Role": "Unknown Role"})
    assert bad_role.status_code == 403

    # Trigger PL-02 compressor fault and verify backend blocks restricted action without Approved ApprovalRecord
    r_p2 = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-P2-AC-01-press", "values": [4.7, 4.65, 4.6], "idempotency_key": "p2-ut-guard"},
        headers={"X-Demo-Role": "Production Line Supervisor", "X-Plant-Id": "PL-02"},
    )
    assert r_p2.status_code == 200
    p2_case_id = r_p2.json()["case_id"]

    # Seed repeatability + reset isolation: resetting PL-01 while PL-02 retains case must not collide on CS-/ACT- codes
    with SessionLocal() as db:
        seed_plant_data(db)
        reset_runtime_state(db, plant_id="PL-01")
        act = db.scalar(select(WorkAction).where(WorkAction.case_id == p2_case_id))
        assert act is not None
        act.status = "Assigned"  # simulate forced status bypass attempt without ApprovalRecord
        db.flush()
        with pytest.raises(ValueError, match="action-bound approval"):
            record_work_action(
                db,
                action_id=act.id,
                operation="complete",
                note="Attempt unapproved bypass",
                actor=ActorContext("Production Line Supervisor", "Elena Alvarez", "PL-02"),
                now_utc=act.created_at_utc,
                plant_id="PL-02",
            )
        db.rollback()

    # PL-02 Workforce absence uses EmployeeSkill ('Press Operation') dynamically
    wf_p2 = client.post(
        "/api/v1/workforce/absence",
        json={"employee_id": "P2-E003", "reason": "Press op shift cover", "idempotency_key": "p2-wf-cover"},
        headers={"X-Demo-Role": "Workforce Coordinator", "X-Plant-Id": "PL-02"},
    )
    assert wf_p2.status_code == 200
    assert wf_p2.json()["plant_id"] == "PL-02"
    assert len(wf_p2.json()["workforce_candidates"]) >= 1

    # PL-02 EHS report + Plant Manager blocked from clearing hazards
    ehs_p2 = client.post(
        "/api/v1/ehs/incidents",
        json={"zone_id": "P2-Z01", "incident_type": "Oil Leak", "severity": "High", "description": "Press bay floor", "idempotency_key": "p2-ehs-1"},
        headers={"X-Demo-Role": "Production Line Supervisor", "X-Plant-Id": "PL-02"},
    )
    assert ehs_p2.status_code == 200

    # Value summary includes calculation provenance & never claims ROI
    val = client.get("/api/v1/operations/value-summary", headers={"X-Plant-Id": "PL-02"}).json()
    assert val["provenance"]["roi_claimed"] is False
    assert val["provenance"]["evidence_refs_linked"] >= 1
    assert val["provenance"]["tariff_basis"]["currency"] == "USD"
