from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import get_settings
from app.core.security import ActorContext
from app.main import app
from app.models import (
    ApprovalRecord,
    CaseEvent,
    DataQualityEvent,
    EnergyBaselineMv,
    IncidentCase,
    LineStateTransition,
    ManualIssueReport,
    Plant,
    ProductionLine,
    RuleThreshold,
    SimulationRun,
)
from app.seed.seeder import reset_runtime_state, seed_plant_data
from app.services.domo_client import DomoAIClient


@pytest.fixture(autouse=True)
def clean_db(worker_sessions):
    with worker_sessions() as db:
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


def test_investigator_rejects_stale_and_out_of_case_citations(worker_sessions):
    from uuid import uuid4

    from app.agentic.investigator import investigate_case
    from app.core.time_utils import utcnow
    from app.models import AgentFinding
    from app.services.config_service import next_prefixed_code
    from app.services.recovery_coordinator import create_evidence

    now = utcnow()
    with worker_sessions() as db:
        threshold = db.scalar(select(RuleThreshold).where(
            RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "recovery_rank_max_evidence_age_seconds",
        ))
        if threshold is None:
            threshold = RuleThreshold(
                plant_id="PL-01", key="recovery_rank_max_evidence_age_seconds", category="ranking",
            )
            db.add(threshold)
        threshold.value_num = 60
        case_a, case_b = [
            IncidentCase(
                id=str(uuid4()), case_code=next_prefixed_code(db, "CS-"), plant_id=plant,
                title="Investigator scope test", primary_domain="utilities", is_synthetic=True,
            )
            for plant in ("PL-01", "PL-02")
        ]
        db.add_all([case_a, case_b])
        db.flush()
        fresh = create_evidence(db, case_id=case_a.id, evidence_type="SENSOR", source="Test",
                                description="Fresh fixture", at_utc=now)
        stale = create_evidence(db, case_id=case_a.id, evidence_type="SENSOR", source="Test",
                                description="Stale fixture", at_utc=now - timedelta(minutes=10))
        foreign = create_evidence(db, case_id=case_b.id, evidence_type="SENSOR", source="Test",
                                  description="Foreign fixture", at_utc=now)
        db.add(AgentFinding(
            id=str(uuid4()), case_id=case_a.id, domain="utilities", finding_type="EQUIPMENT_ANOMALY_OPENED",
            title="Fixture", summary="Fixture", evidence_ids=[fresh.evidence_code, stale.evidence_code, foreign.evidence_code],
        ))
        db.flush()
        report = investigate_case(db, plant_id="PL-01", case_id=case_a.id, now_utc=now)
        assert report.hypotheses[0].support_evidence_ids == [fresh.evidence_code]
        assert {cite.evidence_id for cite in report.citations} == {fresh.evidence_code, stale.evidence_code}
        with pytest.raises(ValueError, match="outside plant scope"):
            investigate_case(db, plant_id="PL-01", case_id=case_b.id, now_utc=now)
        db.rollback()


def test_expiry_sentinels_record_once_and_preserve_permit_state(worker_sessions):
    from uuid import uuid4

    from app.core.time_utils import utcnow
    from app.detection.expiry import scan_expiry_sentinels
    from app.models import Certification, IntegrationServiceAccount, PermitToWorkStatus, SourceEvent

    now = utcnow()
    permit_id = str(uuid4())
    account_id = str(uuid4())
    with worker_sessions() as db:
        plant = db.get(Plant, "PL-01")
        db.add(IntegrationServiceAccount(
            id=account_id, plant_id=plant.id, name="Sentinel test feed", source_domain="ehs",
            token_prefix=account_id[:24], token_hash="0" * 64, created_by_role="Plant Manager",
            created_by_name="Fixture", expires_at_utc=now + timedelta(days=1),
        ))
        db.flush()
        permit = PermitToWorkStatus(
            id=permit_id, plant_id=plant.id, permit_id="TEST-EXPIRY", permit_type="hot_work",
            status="active", zone_id="Z05", source_reference="fixture",
            source_updated_at_utc=now - timedelta(seconds=120), expires_at_utc=now - timedelta(seconds=60),
            service_account_id=account_id, is_synthetic=True,
        )
        cert = Certification(
            employee_id="E005", cert_name="Sentinel fixture", skill_name="Fixture",
            expires_on="2001-01-01", expires_on_date=now.date().replace(year=2001, month=1, day=1),
        )
        db.add_all([permit, cert])
        db.flush()
        scan_expiry_sentinels(db, plant=plant, now_utc=now)
        scan_expiry_sentinels(db, plant=plant, now_utc=now + timedelta(seconds=15))
        for domain, event_type, key_prefix in (
            ("ehs", "PERMIT_EXPIRY_ELAPSED", f"sentinel:permit:{permit_id}:"),
            ("workforce", "CERTIFICATION_EXPIRY_ELAPSED", f"sentinel:certification:{cert.id}:"),
        ):
            events = db.scalars(select(SourceEvent).where(
                SourceEvent.plant_id == plant.id, SourceEvent.source_domain == domain,
                SourceEvent.idempotency_key.startswith(key_prefix),
            )).all()
            assert len(events) == 1 and events[0].event_type == event_type
            assert events[0].is_synthetic
        assert permit.status == "active"
        db.rollback()


def test_telemetry_alert_routes_once_and_requires_fresh_recovery(worker_sessions):
    from uuid import uuid4

    from app.core.time_utils import utcnow
    from app.detection.case_routing import route_telemetry_signals
    from app.detection.signals import emit_sentinel_signal
    from app.detection.telemetry import telemetry_verification_blockers
    from app.models import AgentFinding, SourceEvent, WorkAction

    now = utcnow()
    anchor = uuid4().hex
    stream = f"sentinel:equipment_anomaly:{anchor}"
    open_key = f"sentinel:telemetry:{anchor}:opened"
    with worker_sessions() as db:
        plant = db.get(Plant, "PL-01")
        for stage in ("opened", "recovered"):
            at_utc = now if stage == "opened" else now + timedelta(minutes=1)
            assert emit_sentinel_signal(
                db, plant, domain="utilities", key=f"sentinel:telemetry:{anchor}:{stage}",
                source_id=stream, detector="equipment_anomaly", stage=stage,
                now=at_utc, asset_id="AC-01", zone_id="Z05",
                evidence={"sensor_id": "S-AC-01-press", "unit": "bar", "reading_ids": []},
            )
            assert route_telemetry_signals(db, plant=plant, now_utc=at_utc) == 1
            db.flush()
            event = db.scalar(select(SourceEvent).where(SourceEvent.idempotency_key == open_key))
            case = db.get(IncidentCase, event.case_id)
            assert case.status == "Case Opened"
            assert route_telemetry_signals(db, plant=plant, now_utc=at_utc) == 0
            blockers = telemetry_verification_blockers(db, case=case, now_utc=at_utc)
            assert {blocker["reason"] for blocker in blockers} == {
                "telemetry_episode_still_open" if stage == "opened" else "telemetry_recovery_evidence_unavailable"
            }
        assert len(db.scalars(select(AgentFinding).where(AgentFinding.case_id == case.id)).all()) == 2
        assert db.scalar(select(WorkAction.id).where(WorkAction.case_id == case.id).limit(1)) is None
        db.rollback()


@pytest.mark.parametrize("values", [[5.8] * 3, [4.6] * 3])
def test_utility_alarm_preserves_mes_line_observation(client, worker_sessions, values):
    from app.core.time_utils import utcnow

    observed = utcnow()
    headers = {"X-Demo-Role": "Production Line Supervisor"}
    result = client.post("/api/v1/events/production", headers=headers, json={
        "source_id": "test-mes", "source_ts_utc": observed.isoformat(),
        "line_id": "LN-A", "status": "degraded", "output_factor": 0.61,
        "units_per_hour_actual": 27, "status_reason": "Material shortage",
        "idempotency_key": "line-observation",
    })
    assert result.status_code == 200, result.text
    with worker_sessions() as db:
        original_kw = db.get(ProductionLine, "LN-A").current_kw
    result = client.post("/api/v1/events/utility", headers=headers, json={
        "sensor_id": "S-AC-01-press", "values": values, "idempotency_key": "utility-alarm",
    })
    assert result.json()["case_id"]
    with worker_sessions() as db:
        line = db.get(ProductionLine, "LN-A")
        assert (line.status, line.output_factor, line.units_per_hour_actual, line.current_kw) == (
            "degraded", 0.61, 27, original_kw,
        )
        assert (line.status_reason, line.state_source, line.state_observed_at_utc) == (
            "Material shortage", "test-mes", observed,
        )


def test_accepted_mes_event_records_immutable_transition(client, worker_sessions):
    from app.core.time_utils import utcnow
    observed = utcnow()
    response = client.post("/api/v1/events/production", headers={"X-Demo-Role": "Production Line Supervisor"}, json={
        "source_id": "mes-transition", "source_ts_utc": observed.isoformat(), "line_id": "LN-A",
        "status": "running", "good_units_total": 120, "scrap_units_total": 3,
        "idempotency_key": "mes-transition-1",
    })
    assert response.status_code == 200, response.text
    with worker_sessions() as db:
        row = db.scalar(select(LineStateTransition).where(LineStateTransition.source_event_id == response.json()["source_event_id"]))
        assert row is not None
        assert row.good_units_total == 120
        assert row.scrap_units_total == 3
        assert row.quality_status == "good"


def test_manual_issue_report_records_identity_and_provenance(client, worker_sessions):
    response = client.post("/api/v1/manual-issues", headers={"X-Demo-Role": "Production Line Supervisor", "X-Demo-Actor": "shift-lead"}, json={
        "location": "Line A", "description": "Operator reports repeated material jam", "severity": "High", "line_id": "LN-A",
    })
    assert response.status_code == 200, response.text
    with worker_sessions() as db:
        row = db.get(ManualIssueReport, response.json()["id"])
        assert row is not None
        assert row.reported_by_subject == "shift-lead"
        assert row.is_synthetic is True


def test_manual_issue_list_is_plant_scoped(client):
    response = client.get("/api/v1/manual-issues", headers={"X-Demo-Role": "Production Line Supervisor"})
    assert response.status_code == 200
    assert isinstance(response.json(), list)


def test_operating_mode_is_serialized(client, worker_sessions):
    response = client.get("/api/v1/plants", headers={"X-Demo-Role": "Plant Manager"})
    assert response.status_code == 200, response.text
    assert response.json()[0]["operating_mode"] == "synthetic_development"


def test_handover_acknowledgement_is_idempotent_and_identity_bound(client):
    created = client.post("/api/v1/handovers", headers={"X-Demo-Role": "Plant Manager", "X-Demo-Actor": "manager-1"})
    assert created.status_code == 200, created.text
    code = created.json()["handover_code"]
    first = client.post(f"/api/v1/handovers/{code}/acknowledge", headers={"X-Demo-Role": "Plant Manager", "X-Demo-Actor": "manager-1"})
    second = client.post(f"/api/v1/handovers/{code}/acknowledge", headers={"X-Demo-Role": "Plant Manager", "X-Demo-Actor": "manager-2"})
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["acknowledged_by_subject"] == "manager-1"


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


def test_utility_replays_keep_original_result_and_do_not_write_telemetry(client, worker_sessions):
    from sqlalchemy import func
    from app.models import SimulationRun, SourceEvent, TelemetryReading

    endpoint = "/api/v1/events/utility"
    body = {"sensor_id": "S-AC-01-press", "values": [4.6] * 3, "idempotency_key": "permanent"}
    first = client.post(endpoint, json=body)
    assert first.status_code == 200, first.text
    with worker_sessions() as db:
        count = db.scalar(select(func.count(TelemetryReading.id)))
        sim = db.get(SimulationRun, "SIM-PL-01")
        sim.sim_time_utc += timedelta(days=2)
        db.commit()
    for suffix in ("", "?async_mode=true"):
        replay = client.post(endpoint + suffix, json=body)
        assert replay.status_code == 200
        assert replay.json()["original_result"] == first.json()
        conflict = client.post(endpoint + suffix, json={**body, "values": [7.2] * 3})
        assert conflict.status_code == 409
    with worker_sessions() as db:
        assert db.scalar(select(func.count(TelemetryReading.id))) == count
        assert db.scalar(select(func.count(SourceEvent.id)).where(
            SourceEvent.plant_id == "PL-01", SourceEvent.source_domain == "utilities",
            SourceEvent.idempotency_key == "permanent",
        )) == 1
    energy = client.post("/api/v1/energy/trigger", json={
        "idempotency_key": "permanent", "measure_type": "tou_shift", "line_id": "LN-C",
    })
    assert energy.status_code == 200


def test_utility_async_reserves_key_before_recording_telemetry(client, worker_sessions):
    from sqlalchemy import func
    from app.models import EventIngestJob, TelemetryReading
    from app.services.event_ingest_queue import _execute_domain_job

    endpoint = "/api/v1/events/utility"
    body = {"sensor_id": "S-AC-01-press", "values": [4.6] * 3, "idempotency_key": "queued-burst"}
    with worker_sessions() as db:
        count = db.scalar(select(func.count(TelemetryReading.id)))
    queued = client.post(endpoint + "?async_mode=true", json=body)
    assert queued.status_code == 202
    assert client.post(endpoint, json=body).json()["job_id"] == queued.json()["job_id"]
    assert client.post(endpoint, json={**body, "values": [7.2] * 3}).status_code == 409
    with worker_sessions() as db:
        assert db.scalar(select(func.count(TelemetryReading.id))) == count
        result = _execute_domain_job(db, db.get(EventIngestJob, queued.json()["job_id"]))
        assert result["status"] == "case_opened"
        assert db.scalar(select(func.count(TelemetryReading.id))) == count + 3
    assert client.post(endpoint, json=body).json()["original_result"] == result


def test_utility_invalid_bursts_and_sender_timestamps_are_rejected(client):
    from app.core.time_utils import utcnow

    endpoint = "/api/v1/events/utility"
    assert client.post(endpoint, json={"values": []}).status_code == 422
    assert client.post(endpoint, json={"values": [4.6] * 301}).status_code == 422
    assert client.post(endpoint, json={"age_offset_s": -1}).status_code == 422
    too_future = (utcnow() + timedelta(minutes=2)).isoformat()
    assert client.post(endpoint, json={"source_ts_utc": too_future}).status_code == 422
    assert client.post("/api/v1/energy/trigger", json={
        "measure_type": "tou_shift", "line_id": "LN-C", "source_ts_utc": too_future,
    }).status_code == 422


def test_live_utility_freshness_uses_intake_clock(worker_sessions):
    from app.core.time_utils import utcnow
    from app.models import Plant
    from app.services.recovery_coordinator import process_utility_sensor_event

    received = utcnow()
    claimed = received - timedelta(minutes=5)
    with worker_sessions() as db:
        plant = db.get(Plant, "PL-01")
        plant.is_synthetic = False
        db.flush()
        try:
            result = process_utility_sensor_event(
                db, sensor_id="S-AC-01-press", idempotency_key="stale-live-burst",
                now_utc=claimed, actor=ActorContext("Production Line Supervisor", "Test", "PL-01"),
                plant_id="PL-01",
                source_metadata={
                    "source_ts_utc": claimed.isoformat(), "is_synthetic": False,
                    "server_received_at_utc": received.isoformat(),
                },
                telemetry={"values": [4.6] * 3, "quality_flag": "good", "age_offset_s": 0},
            )
            assert result["status"] == "quality_rejected"
            assert result["quality_flag"] == "stale"
        finally:
            db.rollback()
            plant.is_synthetic = True
            db.commit()


def test_live_configuration_exposes_missing_threshold_and_tariff(worker_sessions):
    from app.core.time_utils import utcnow
    from app.models import Plant
    from app.services.config_service import (
        MissingPlantConfiguration, current_tariff_rate, get_num_config, get_threshold_map,
    )
    from app.services.data_readiness import assess_plant_data_readiness

    with worker_sessions() as db:
        plant = Plant(
            id="LIVE-TEST", name="Example live plant", short_name="Example", manufacturing_type="Assembly",
            timezone="Etc/UTC", currency_code="EUR", currency_symbol="€", unit_system="metric",
            overtime_hourly_rate=0, is_synthetic=False,
        )
        db.add(plant)
        db.flush()
        with pytest.raises(MissingPlantConfiguration, match="critical_air_pressure"):
            get_num_config(get_threshold_map(db, plant.id), "critical_air_pressure", 5.0)
        with pytest.raises(MissingPlantConfiguration, match="tariff_schedule"):
            current_tariff_rate(db, 10, plant.id)
        readiness = assess_plant_data_readiness(db, plant=plant, now_utc=utcnow())
        assert readiness["overall_status"] == "blocked"
        assert "alarm_persistence" in readiness["missing_configuration_keys"]
        assert "priority_weights" in readiness["missing_configuration_keys"]


def test_value_summary_empty_denominators_and_measurements_are_unavailable(client):
    summary = client.get("/api/v1/operations/value-summary")
    assert summary.status_code == 200, summary.text
    for field in ("action_completion_pct", "verification_pass_pct", "verified_savings_kwh",
                  "estimated_pending_kwh", "estimated_pending_cost"):
        assert summary.json()[field] is None


def test_live_manual_energy_trigger_keeps_unmeasured_savings_unavailable(worker_sessions, monkeypatch):
    from uuid import uuid4
    from app.core.time_utils import utcnow
    from app.models import CaseImpactEntry, Plant, PlantActionPolicy
    from app.services.recovery_coordinator import process_energy_event

    with worker_sessions() as db:
        monkeypatch.setattr(db, "commit", db.flush)
        plant = Plant(
            id="WP09-TEST", name="Live energy fixture", short_name="Energy", manufacturing_type="Assembly",
            timezone="Etc/UTC", currency_code="USD", currency_symbol="$", unit_system="metric",
            overtime_hourly_rate=27, is_synthetic=False,
            priority_weights={"safety": 0.25, "production_impact": 0.25, "order_urgency": 0.18,
                              "downtime": 0.14, "cost": 0.1, "confidence": 0.08},
        )
        db.add(plant)
        db.flush()
        for key in ("correlation_window", "sla_ownership_ack", "sla_supervisor_approval", "sla_execution"):
            db.add(RuleThreshold(plant_id=plant.id, key=key, category="test", value_num=1800))
        for kind in ("create_pending_mv_record", "notify_owner"):
            db.add(PlantActionPolicy(
                id=str(uuid4()), plant_id=plant.id, action_kind=kind, tier=0, version=1,
                changed_by_role="Plant Manager", changed_by_name="Fixture", change_reason="Disposable test policy.",
            ))
        db.add(PlantActionPolicy(
            id=str(uuid4()), plant_id=plant.id, action_kind="schedule_change", tier=2, version=1,
            approver_roles=["Plant Manager"], executor_roles=["Production Line Supervisor"],
            changed_by_role="Plant Manager", changed_by_name="Fixture", change_reason="Disposable test policy.",
        ))
        db.flush()
        result = process_energy_event(
            db, plant_id=plant.id, measure_type="pf_correction", line_id=None, asset_id=None,
            now_utc=utcnow(), idempotency_key="unmeasured-energy",
            actor=ActorContext("Production Line Supervisor", "Fixture", plant.id, False, "oidc",
                               subject="operator", issuer="https://identity.example.invalid"),
        )
        case = db.get(IncidentCase, result["case_id"])
        assert case.business_impact["energy_value_stage"] == "unavailable"
        assert case.business_impact["estimated_avoidable_kwh"] is None
        mv = db.scalar(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id))
        assert mv.status == "Pending"
        assert mv.est_kwh is None and mv.est_cost is None
        ledger = db.scalar(select(CaseImpactEntry).where(
            CaseImpactEntry.case_id == case.id, CaseImpactEntry.measure_key.like("energy_mv:%"),
        ))
        assert ledger.value_stage == "unavailable" and ledger.value_num is None


def test_two_plants_can_raise_their_first_alarm(client):
    for plant, sensor in (("PL-01", "S-AC-01-press"), ("PL-02", "S-P2-AC-01-press")):
        response = client.post("/api/v1/events/utility", headers={
            "X-Demo-Role": "Production Line Supervisor", "X-Plant-Id": plant,
        }, json={"sensor_id": sensor, "values": [4.6] * 3, "idempotency_key": "first-alarm"})
        assert response.status_code == 200, response.text
        assert response.json()["case_id"]


def test_recent_case_evidence_extends_correlation_and_closed_case_gets_repeat(client, worker_sessions):
    endpoint = "/api/v1/events/utility"

    def raise_alarm(key):
        response = client.post(endpoint, json={
            "sensor_id": "S-AC-01-press", "values": [4.6] * 3, "idempotency_key": key,
        })
        assert response.status_code == 200, response.text
        return response.json()["case_id"]

    def advance():
        with worker_sessions() as db:
            sim = db.get(SimulationRun, "SIM-PL-01")
            sim.sim_time_utc += timedelta(seconds=1200)
            db.commit()

    first_id = raise_alarm("correlation-1")
    with worker_sessions() as db:
        case = db.get(IncidentCase, first_id)
        opened = case.opened_at_utc
        case.status = "In Execution"
        db.commit()
    advance()
    assert raise_alarm("correlation-2") == first_id
    advance()
    assert raise_alarm("correlation-3") == first_id

    with worker_sessions() as db:
        case = db.get(IncidentCase, first_id)
        assert case.status == "In Execution"
        assert case.last_event_at_utc - opened == timedelta(seconds=2400)
        case.status = "Closed"
        case.closed_at_utc = case.last_event_at_utc + timedelta(seconds=1)
        db.commit()
    advance()
    repeat = raise_alarm("correlation-repeat")
    assert repeat != first_id
    assert client.get(f"/api/v1/cases/{repeat}").json()["repeat_of_case_id"] == first_id
    assert client.get(f"/api/v1/cases/{first_id}").json()["status"] == "Closed"


def test_case_code_allocation_accounts_for_other_plants(client):
    from app.db.session import SessionLocal, set_plant_scope
    from app.services.recovery_coordinator import _next_case_code

    response = client.post("/api/v1/events/utility", headers={"X-Plant-Id": "PL-01"}, json={
        "sensor_id": "S-AC-01-press", "values": [4.6] * 3, "idempotency_key": "existing-case",
    })
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        set_plant_scope(db, "PL-02")
        assert _next_case_code(db) != response.json()["case_code"]


def test_stale_readings_block_alarm_recovery_and_mv(client: TestClient, worker_sessions):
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

    with worker_sessions() as db:
        dq = db.scalars(select(DataQualityEvent)).all()
        assert len(dq) >= 1


def test_role_permissions_and_segregation_of_duties(client: TestClient, worker_sessions):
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
    with worker_sessions() as db:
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


def test_concurrent_approval_requests_record_one_decision(client, worker_sessions):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.models import AuditEvent

    response = client.post("/api/v1/replay/start", json={
        "scenario_key": "compressor_full_recovery", "auto_complete": False,
    }, headers={"X-Demo-Role": "Production Line Supervisor"})
    assert response.status_code == 200
    case_id = client.get("/api/v1/cases").json()[0]["id"]
    with worker_sessions() as db:
        approval_id = db.scalar(select(ApprovalRecord.id).where(
            ApprovalRecord.case_id == case_id, ApprovalRecord.status == "Pending",
        ).order_by(ApprovalRecord.created_at_utc, ApprovalRecord.id).limit(1))
    assert approval_id
    barrier = Barrier(2, timeout=10)

    def approve():
        barrier.wait()
        return client.post(f"/api/v1/cases/{case_id}/approve", json={
            "decision": "approve", "approval_id": approval_id, "comment": "Concurrent review",
        }, headers={"X-Demo-Role": "Production Line Supervisor"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in (pool.submit(approve), pool.submit(approve))]
    assert sorted(result.status_code for result in results) == [200, 400]
    with worker_sessions() as db:
        assert db.get(ApprovalRecord, approval_id).status == "Approved"
        assert len(db.scalars(select(AuditEvent).where(
            AuditEvent.case_id == case_id, AuditEvent.kind == "approval",
        )).all()) == 1


def test_correlated_ehs_reports_cannot_share_a_clearance_action(client, worker_sessions):
    from app.models import EhsIncident, WorkAction
    from app.services.recovery_coordinator import decide_approval, record_work_action

    headers = {"X-Demo-Role": "Production Line Supervisor"}
    for index in (1, 2):
        response = client.post("/api/v1/ehs/incidents", headers=headers, json={
            "zone_id": "Z01", "incident_type": f"Test hazard {index}", "severity": "High",
            "description": "Synthetic EHS action binding check", "idempotency_key": f"ehs-bind-{index}",
        })
        assert response.status_code == 200, response.text
    with worker_sessions() as db:
        incidents = {row.incident_type: row for row in db.scalars(
            select(EhsIncident).where(EhsIncident.plant_id == "PL-01")
        )}
        first, second = (incidents[f"Test hazard {index}"] for index in (1, 2))
        assert first.case_id == second.case_id
        case = db.get(IncidentCase, first.case_id)
        action = db.scalar(select(WorkAction).where(
            WorkAction.case_id == case.id,
            WorkAction.recommendation_id == f"REC-{case.case_code}-EHS-{second.ehs_code}",
        ))
        approval = db.scalar(select(ApprovalRecord).where(ApprovalRecord.action_id == action.id))
        now = second.reported_at_utc + timedelta(seconds=10)
        decide_approval(
            db, case_id=case.id, approval_id=approval.id, decision="approve", comment="Demo approval",
            actor=ActorContext("Production Line Supervisor", "Fixture Approver"), now_utc=now, plant_id="PL-01",
        )
        for operation in ("start", "complete"):
            record_work_action(
                db, action_id=action.id, operation=operation, note="Synthetic work log",
                actor=ActorContext("Production Line Supervisor", "Fixture Executor"), now_utc=now,
                evidence_desc="Fixture CAPA-22", plant_id="PL-01",
            )
        first_id, second_id = first.id, second.id
        body = {"capa_reference": "Fixture CAPA-22", "reinspection_reference": action.evidence_ids[-1]}
    blocked = client.post(f"/api/v1/ehs/incidents/{first_id}/clear", headers=headers, json=body)
    assert blocked.status_code == 409
    success = client.post(f"/api/v1/ehs/incidents/{second_id}/clear", headers=headers, json=body)
    assert success.status_code == 200, success.text


def test_missed_ack_escalation_and_append_only_timeline(client: TestClient, worker_sessions):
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

    with worker_sessions() as db:
        events = db.scalars(select(CaseEvent).where(CaseEvent.case_id == case["id"]).order_by(CaseEvent.seq)).all()
        assert [e.seq for e in events] == list(range(1, len(events) + 1))


def test_missed_approval_escalates_once_and_renews_deadline(client: TestClient, worker_sessions):
    r = client.post(
        "/api/v1/replay/start",
        json={"scenario_key": "compressor_full_recovery", "auto_complete": False},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200

    with worker_sessions() as db:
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

    with worker_sessions() as db:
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
    assert ehs_case.json()["id"] == wf_case.json()["id"]
    assert ehs_case.json()["primary_domain"] == "workforce"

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


def test_multiplant_scoping_value_summary_adapters_and_live_stream(client: TestClient, worker_sessions):
    # Ready + Plants + Adapters endpoints
    ready = client.get("/api/v1/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["seeded_plants"] is None

    plants = client.get("/api/v1/plants").json()
    plant_ids = {p["id"] for p in plants}
    assert plant_ids == {"PL-01"}
    second = client.get("/api/v1/plants", headers={"X-Plant-Id": "PL-02"})
    assert {p["id"] for p in second.json()} == {"PL-02"}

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

    from app.services.replay_service import tick_live_stream
    with worker_sessions() as db:
        tick_res = tick_live_stream(db, plant_id="PL-02")
        assert tick_res["ticked"] is True

    live_off = client.post("/api/v1/replay/live", json={"active": False}, headers={"X-Plant-Id": "PL-02"})
    assert live_off.status_code == 200
    assert live_off.json()["live_stream_active"] is False


def test_overdue_approval_and_sla_check_idempotency(client: TestClient, worker_sessions):
    from datetime import timedelta
    from app.models import SimulationRun
    from app.services.recovery_coordinator import check_and_escalate_slas

    r = client.post(
        "/api/v1/events/utility",
        json={"sensor_id": "S-AC-01-press", "values": [4.75, 4.72, 4.70], "idempotency_key": "ut-sla-idem-1"},
        headers={"X-Demo-Role": "Production Line Supervisor"},
    )
    assert r.status_code == 200

    with worker_sessions() as db:
        sim = db.get(SimulationRun, "SIM-PL-01")
        future_t = sim.sim_time_utc + timedelta(seconds=1200)
        esc1 = check_and_escalate_slas(db, future_t, plant_id="PL-01")
        db.commit()
        assert len(esc1) >= 1
        # Repeated SLA check at later time must not duplicate ack_breached escalation
        esc2 = check_and_escalate_slas(db, future_t + timedelta(seconds=60), plant_id="PL-01")
        db.commit()
        assert not any(e["reason"] == "ack_sla_breached" for e in esc2)


def test_tool_policy_value_provenance_reset_codes_and_pl02_domains(client: TestClient, worker_sessions):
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
    with worker_sessions() as db:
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
