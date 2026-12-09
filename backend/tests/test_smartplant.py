from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import get_settings
from app.core.security import ActorContext
from app.db.session import SessionLocal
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
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 3.0
        reset_runtime_state(db)
    yield


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def test_rule_persistence_requires_configured_samples(client: TestClient):
    # Single 1s dip below 6.0 bar should NOT trigger alarm/case (persistence=3)
    r = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.6], "quality_flag": "good", "idempotency_key": "dip-1"},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "normal_or_pending_persistence"
    assert client.get("/api/v1/cases").json() == []

    # 3 consecutive breach readings trigger R1 and open ONE case
    r2 = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.65, 4.60, 4.55], "quality_flag": "good", "idempotency_key": "dip-3"},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "case_opened"
    cases = client.get("/api/v1/cases").json()
    assert len(cases) == 1
    assert set(cases[0]["affected_lines"]) >= {"LN-A", "LN-B", "LN-C"}


def test_idempotent_duplicate_event_suppression(client: TestClient):
    r = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "duplicate_replayed_event", "auto_complete": True},
        headers={"X-Demo-Role": "Shift Lead"},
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
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["status"] == "quality_rejected"
    assert len(client.get("/api/v1/cases").json()) == 0

    # Full stale_meter replay blocks recovery and rejects Energy M&V
    r_sc = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "stale_meter", "auto_complete": True},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r_sc.status_code == 200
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
        headers={"X-Demo-Role": "Shift Lead"},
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

    # Shift Lead CAN approve Level 0
    r_sl = client.post(
        f"/api/v1/cases/{case_id}/approve",
        json={"decision": "approve", "comment": "Approved by Shift Lead"},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r_sl.status_code == 200
    assert r_sl.json()["status"] == "Approved"

    # Shift Lead CANNOT modify thresholds (Plant Head / Admin only)
    r_cfg_denied = client.put(
        "/api/v1/config/thresholds",
        json={"key": "alarm_persistence", "value_num": 5},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r_cfg_denied.status_code == 403

    r_cfg_ok = client.put(
        "/api/v1/config/thresholds",
        json={"key": "alarm_persistence", "value_num": 4},
        headers={"X-Demo-Role": "Plant Head"},
    )
    assert r_cfg_ok.status_code == 200
    assert r_cfg_ok.json()["value_num"] == 4
    # Restore default persistence=3 for subsequent tests
    client.put(
        "/api/v1/config/thresholds",
        json={"key": "alarm_persistence", "value_num": 3},
        headers={"X-Demo-Role": "Plant Head"},
    )


def test_impact_ranking_and_configurable_weights(client: TestClient):
    client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": False},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    case = client.get("/api/v1/cases").json()[0]
    assert case["priority_score"] > 60
    assert len(case["priority_breakdown"]["factors"]) == 6
    assert len(case["priority_breakdown"]["sources"]) >= 4


def test_missed_ack_escalation_and_append_only_timeline(client: TestClient):
    r = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "missed_ack_escalation", "auto_complete": True},
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r.status_code == 200
    escs = r.json()["details"]["escalations"]
    assert len(escs) == 1
    assert escs[0]["to_role"] == "Department Manager"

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
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r.status_code == 200

    with SessionLocal() as db:
        approval = db.scalar(select(ApprovalRecord).where(ApprovalRecord.status == "Pending"))
        sim = db.get(SimulationRun, "SIM-CURRENT")
        assert approval is not None and sim is not None
        case_id = approval.case_id
        approval.due_utc = sim.sim_time_utc - timedelta(seconds=1)
        db.commit()

    checked = client.post("/api/v1/slas/check")
    assert checked.status_code == 200
    escalations = checked.json()["escalated"]
    assert len(escalations) == 1
    assert escalations[0]["reason"] == "missed_approval"
    assert escalations[0]["to_role"] == "Department Manager"

    with SessionLocal() as db:
        records = db.scalars(
            select(ApprovalRecord).where(ApprovalRecord.case_id == case_id).order_by(ApprovalRecord.level)
        ).all()
        assert [(record.level, record.status) for record in records] == [(0, "Escalated"), (1, "Pending")]
        assert records[-1].due_utc is not None
        assert records[-1].required_roles == ["Department Manager", "Plant Head"]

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
        headers={"X-Demo-Role": "Shift Lead"},
    )
    assert r_fail.status_code == 200
    assert r_fail.json()["details"]["status"] == "Verification Failed"
    case_fail = client.get("/api/v1/cases").json()[0]
    assert case_fail["status"] == "Verification Failed"
    assert case_fail["verification_failures"] == 1

    # Equipment recovers (pressure stable) while production remains stopped -> continues case & routes next investigation
    r_split = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "equipment_without_production_recovery", "auto_complete": True},
        headers={"X-Demo-Role": "Shift Lead"},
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
        headers={"X-Demo-Role": "Shift Lead"},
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
        headers={"X-Demo-Role": "Shift Lead"},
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
        headers={"X-Demo-Role": "Workforce Manager"},
    )
    assert wf_case.status_code == 200
    assert wf_case.json()["primary_domain"] == "workforce"

    # 2) Energy ToU entry point
    en_case = client.post(
        "/api/v1/energy/trigger",
        json={"measure_type": "tou_shift", "line_id": "LN-C"},
        headers={"X-Demo-Role": "Energy Manager"},
    )
    assert en_case.status_code == 200
    assert en_case.json()["primary_domain"] == "energy"

    # 3) EHS human-reported entry point
    ehs_case = client.post(
        "/api/v1/ehs/incidents",
        json={"zone_id": "Z01", "incident_type": "Coolant Spill", "severity": "High", "description": "Spill near CNC-A1"},
        headers={"X-Demo-Role": "EHS Officer"},
    )
    assert ehs_case.status_code == 200
    assert ehs_case.json()["primary_domain"] == "ehs"

    # 4) Handover & Copilot deterministic fallback work cleanly without Domo
    ho = client.post("/api/v1/handovers", headers={"X-Demo-Role": "Shift Lead"})
    assert ho.status_code == 200
    assert ho.json()["summary_source"] == "deterministic_fallback"

    chat = client.post("/api/v1/copilot/chat", json={"message": "What is open?"}, headers={"X-Demo-Role": "Shift Lead"})
    assert chat.status_code == 200
    assert chat.json()["source"] == "deterministic_fallback"
    get_settings.cache_clear()
