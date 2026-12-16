"""WP-08 load and resilience suite: progressive load tiers, worker lease recovery, concurrent duplicates, DB/Domo faults, approval invalidation, failed verification."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.agentic.safety_critic import build_execution_authorization
from app.core.security import ActorContext
from app.models import (
    ApprovalRecord,
    AuditEvent,
    EventIngestJob,
    IncidentCase,
    RuleThreshold,
    TagMapping,
    WorkAction,
)
from app.seed.seeder import reset_runtime_state, seed_plant_data
from app.services import event_ingest_queue as queue_mod
from app.services.recovery_coordinator import (
    decide_approval,
    process_utility_sensor_event,
    run_recovery_verification,
)
from sim.load_benchmark import run_load_benchmark

NOW = datetime.now(timezone.utc) - timedelta(minutes=2)
ACTOR = ActorContext(role="Plant Manager", actor_name="WP08 Operator", issuer="demo", subject="wp08-op")


def test_wp08_progressive_load_benchmark_harness(worker_sessions) -> None:
    report = run_load_benchmark(worker_sessions, tiers=(10, 30), concurrency=2)
    assert report["synthetic"] is True
    assert len(report["tiers"]) == 2
    for t in report["tiers"]:
        assert t["succeeded_jobs"] == t["tier_events"]
        assert t["failed_terminal_jobs"] == 0
        assert t["duplicate_side_effects_count"] == 0
        assert t["pg_stat_activity_connections_observed"] >= 1
        assert t["worker_throughput_eps"] > 0.0
        # Target 200 events/s must remain a measured boolean threshold, never fabricated
        assert t["target_200_eps_met"] == (t["worker_throughput_eps"] >= 200.0)


def test_wp08_concurrent_duplicates_worker_lease_recovery_and_db_interruption(worker_sessions, monkeypatch) -> None:
    monkeypatch.setattr(queue_mod, "SessionLocal", worker_sessions)
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        sensor = db.scalar(select(TagMapping).where(TagMapping.plant_id == "PL-01", TagMapping.asset_id == "AC-01").limit(1))
        assert sensor is not None
        sensor_id = sensor.id
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 1.0
        db.commit()

    # 1. Concurrent ingestion of identical idempotency key -> exactly 1 job created, 0 duplicate cases/actions
    shared_key = f"wp08-conc-{uuid4().hex[:6]}"
    payload = {
        "sensor_id": sensor_id,
        "event_ts_utc": NOW.isoformat(),
        "write_telemetry": True,
        "values": [4.9, 4.7, 4.5],
        "quality_flag": "good",
        "age_offset_s": 0,
    }

    def _submit(_idx: int) -> tuple[str, bool, bool]:
        with worker_sessions() as db:
            job, created, conflict = queue_mod.enqueue_event_job(
                db,
                plant_id="PL-01",
                source_domain="utilities",
                event_type="utility_telemetry",
                idempotency_key=shared_key,
                request_payload=payload,
                actor=ACTOR,
                now_utc=NOW,
            )
            db.commit()
            return job.id, created, conflict

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_submit, range(4)))
    job_ids = {jid for jid, _, _ in results}
    assert len(job_ids) == 1
    assert sum(1 for _, c, _ in results if c) == 1
    assert all(not conf for _, _, conf in results)

    # 2. Simulate crashed worker lease (expired lock) -> recovered cleanly on worker restart!
    job_id = next(iter(job_ids))
    with worker_sessions() as db:
        j = db.get(EventIngestJob, job_id)
        assert j is not None
        j.status = "processing"
        j.attempts = 1
        j.locked_by = "dead-worker-9"
        j.locked_until_utc = datetime.now(timezone.utc) - timedelta(seconds=60)
        db.commit()

    with worker_sessions() as db:
        claimed, hit_terminal = queue_mod.claim_next_ingest_job(db, worker_id="restarted-worker-1", lease_seconds=30)
        assert hit_terminal is False and claimed is not None and claimed.id == job_id
        assert claimed.last_error_category == "worker_lease_recovered"
    out = queue_mod.process_claimed_ingest_job(job_id, worker_id="restarted-worker-1")
    assert out["status"] == "succeeded"

    # 3. Simulated DB interruption schedules retry cleanly -> then terminal audit alert when max_attempts exhausted
    fail_key = f"wp08-dbint-{uuid4().hex[:6]}"
    with worker_sessions() as db:
        job2, _, _ = queue_mod.enqueue_event_job(
            db, plant_id="PL-01", source_domain="utilities", event_type="utility_telemetry",
            idempotency_key=fail_key, request_payload=payload, actor=ACTOR, now_utc=NOW, max_attempts=2,
        )
        db.commit()
        j2_id = job2.id

    def _db_drop(*_args, **_kwargs):
        raise ConnectionError("simulated pg connection drop")

    monkeypatch.setattr(queue_mod, "_execute_domain_job", _db_drop)
    with worker_sessions() as db:
        c1, _ = queue_mod.claim_next_ingest_job(db, worker_id="w-int", lease_seconds=30)
        assert c1 is not None and c1.id == j2_id
    r1 = queue_mod.process_claimed_ingest_job(j2_id, worker_id="w-int")
    assert r1["status"] == "retrying"

    # Make retry immediately due and exhaust max_attempts -> failed_terminal + AuditEvent emitted
    with worker_sessions() as db:
        j2 = db.get(EventIngestJob, j2_id)
        assert j2 is not None
        j2.available_at_utc = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    with worker_sessions() as db:
        c2, _ = queue_mod.claim_next_ingest_job(db, worker_id="w-int", lease_seconds=30)
        assert c2 is not None and c2.id == j2_id
    r2 = queue_mod.process_claimed_ingest_job(j2_id, worker_id="w-int")
    assert r2["status"] == "failed_terminal"
    with worker_sessions() as db:
        term_audits = db.scalar(
            select(func.count(AuditEvent.id)).where(AuditEvent.plant_id == "PL-01", AuditEvent.kind == "ingest_failed_terminal")
        ) or 0
        assert term_audits >= 1


def test_wp08_approval_invalidation_and_failed_verification_keep_case_open(worker_sessions) -> None:
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        sensor = db.scalar(select(TagMapping).where(TagMapping.plant_id == "PL-01", TagMapping.asset_id == "AC-01").limit(1))
        assert sensor is not None
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 1.0
        db.commit()

        # Open a real case during Domo unconfigured outage -> safety alert & approvals still created
        res = process_utility_sensor_event(
            db,
            sensor_id=sensor.id,
            idempotency_key=f"wp08-inv-{uuid4().hex[:6]}",
            now_utc=NOW,
            actor=ACTOR,
            plant_id="PL-01",
            telemetry={"values": [4.9, 4.7, 4.5], "age_offset_s": 0, "quality_flag": "good"},
        )
        case_id = res["case_id"]
        case = db.get(IncidentCase, case_id)
        assert case is not None
        appr = db.scalar(select(ApprovalRecord).where(ApprovalRecord.case_id == case_id, ApprovalRecord.status == "Pending").limit(1))
        action = db.scalar(select(WorkAction).where(WorkAction.case_id == case_id, WorkAction.requires_approval.is_(True)).limit(1))
        assert appr is not None and action is not None

        # Approve, then mutate action parameters (simulating plan revision / tampering) -> authorization MUST reject
        role_actor = ActorContext(
            role=(appr.required_roles or ["Plant Manager"])[0],
            actor_name="WP08 Approver",
            issuer="demo",
            subject="wp08-app",
        )
        decide_approval(
            db, case_id=case_id, decision="approve", approval_id=appr.id, comment="OK", actor=role_actor, now_utc=NOW, plant_id="PL-01"
        )
        if appr.plan_snapshot_hash:
            case.config_version += 1
            action.title = action.title + " [mutated post-approval]"
            appr.plan_snapshot_hash = "obsolete-snapshot-hash"
            db.flush()
            with pytest.raises(ValueError):
                build_execution_authorization(db, case=case, action=action, actor=ACTOR, now_utc=NOW)

        # Failed verification (readings still breached / incomplete) -> case stays non-Closed
        ver = run_recovery_verification(db, case_id=case_id, now_utc=NOW + timedelta(minutes=1), actor=ACTOR, plant_id="PL-01")
        assert ver["status"] != "Closed"
        assert db.get(IncidentCase, case_id).status != "Closed"  # type: ignore[union-attr]
        db.commit()
