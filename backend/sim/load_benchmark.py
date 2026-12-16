"""Reproducible WP-08 load & resilience benchmark harness for SmartPlant's PostgreSQL EventIngestJob worker."""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, text

from app.agentic.investigator import perform_detached_investigation
from app.core.security import ActorContext
from app.models import AuditEvent, EventIngestJob, IncidentCase, RuleThreshold, TagMapping
from app.seed.seeder import reset_runtime_state, seed_plant_data
from app.services import event_ingest_queue as queue_mod


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 2)


def run_load_benchmark(
    session_factory: Any,
    *,
    tiers: tuple[int, ...] = (20, 60, 120),
    concurrency: int = 2,
    plant_id: str = "PL-01",
    benchmark_target_eps: float = 200.0,
) -> dict[str, Any]:
    """
    Execute progressive workload tiers against PostgreSQL EventIngestJob + worker drain
    and measure actual sustained throughput, latency percentiles, DB connections, and duplicate safety.
    """
    orig_session_local = queue_mod.SessionLocal
    queue_mod.SessionLocal = session_factory
    actor = ActorContext(
        role="Plant Manager",
        actor_name="WP08 Benchmark",
        plant_id=plant_id,
        is_synthetic_role_switch=True,
        auth_mode="demo",
        issuer="demo",
        subject="wp08-bench",
    )

    try:
        with session_factory() as db:
            seed_plant_data(db)
            reset_runtime_state(db, plant_id)
            sensor = db.scalar(select(TagMapping).where(TagMapping.plant_id == plant_id, TagMapping.asset_id == "AC-01").limit(1))
            if sensor is None:
                sensor = db.scalar(select(TagMapping).where(TagMapping.plant_id == plant_id).limit(1))
            assert sensor is not None
            sensor_id = sensor.id
            rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == plant_id, RuleThreshold.key == "alarm_persistence"))
            if rt:
                rt.value_num = 1.0
            db.commit()

        tier_results: list[dict[str, Any]] = []
        run_tag = uuid4().hex[:6]

        for tier_n in tiers:
            base_ts = datetime.now(timezone.utc) - timedelta(seconds=tier_n + 5)
            # Keep distinct idempotency keys across benchmark tiers; also inject explicit duplicates for safety check
            t_ingest_0 = time.monotonic()
            enqueued_keys: list[str] = []
            with session_factory() as db:
                for i in range(tier_n):
                    ikey = f"wp08-{run_tag}-{tier_n}-{i}"
                    enqueued_keys.append(ikey)
                    queue_mod.enqueue_event_job(
                        db,
                        plant_id=plant_id,
                        source_domain="utilities",
                        event_type="utility_telemetry",
                        idempotency_key=ikey,
                        request_payload={
                            "sensor_id": sensor_id,
                            "event_ts_utc": (base_ts + timedelta(milliseconds=i * 10)).isoformat(),
                            "write_telemetry": True,
                            "values": [4.9, 4.7, 4.6],
                            "quality_flag": "good",
                            "age_offset_s": 0,
                        },
                        actor=actor,
                        now_utc=base_ts,
                    )
                db.commit()
            ingest_sec = max(0.001, time.monotonic() - t_ingest_0)

            with session_factory() as qdb:
                peak_queue_depth = int(
                    qdb.scalar(
                        select(func.count(EventIngestJob.id)).where(
                            EventIngestJob.plant_id == plant_id,
                            EventIngestJob.status.in_(["queued", "retrying", "processing"]),
                        )
                    ) or 0
                )

            # Drain via bounded concurrent workers mimicking worker.py ThreadPoolExecutor
            t_work_0 = time.monotonic()

            def _drain_slice(worker_idx: int) -> int:
                done = 0
                wid = f"wp08-worker-{worker_idx}"
                while True:
                    proc, _fail = queue_mod.drain_ingest_queue_once(
                        worker_id=wid, batch_limit=16, lease_seconds=45,
                    )
                    done += proc
                    if proc == 0:
                        break
                return done

            with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
                list(pool.map(_drain_slice, range(max(1, concurrency))))
            work_sec = max(0.001, time.monotonic() - t_work_0)

            with session_factory() as db:
                jobs = db.scalars(
                    select(EventIngestJob).where(
                        EventIngestJob.plant_id == plant_id,
                        EventIngestJob.idempotency_key.in_(enqueued_keys),
                    )
                ).all()
                latencies_ms = sorted(
                    max(0.0, (j.completed_at_utc - j.received_at_utc).total_seconds() * 1000.0)
                    for j in jobs
                    if j.completed_at_utc and j.received_at_utc
                )
                case_count_before_dup = db.scalar(select(func.count(IncidentCase.id)).where(IncidentCase.plant_id == plant_id)) or 0
                audit_alerts = db.scalar(
                    select(func.count(AuditEvent.id)).where(AuditEvent.plant_id == plant_id)
                ) or 0

                # Submit exact duplicate batch -> verify 0 extra cases or side effects
                dup_created = 0
                for idx, ikey in enumerate(enqueued_keys[: min(10, len(enqueued_keys))]):
                    _, created, conflict = queue_mod.enqueue_event_job(
                        db,
                        plant_id=plant_id,
                        source_domain="utilities",
                        event_type="utility_telemetry",
                        idempotency_key=ikey,
                        request_payload={
                            "sensor_id": sensor_id,
                            "event_ts_utc": (base_ts + timedelta(milliseconds=idx * 10)).isoformat(),
                            "write_telemetry": True,
                            "values": [4.9, 4.7, 4.6],
                            "quality_flag": "good",
                            "age_offset_s": 0,
                        },
                        actor=actor,
                        now_utc=base_ts,
                    )
                    if created or conflict:
                        dup_created += 1
                db.commit()
                case_count_after_dup = db.scalar(select(func.count(IncidentCase.id)).where(IncidentCase.plant_id == plant_id)) or 0

                # Measure bounded investigation latency on correlated case
                case_obj = db.scalar(
                    select(IncidentCase).where(IncidentCase.plant_id == plant_id).order_by(IncidentCase.opened_at_utc.desc()).limit(1)
                )
                inv_ms = 0.0
                if case_obj is not None:
                    t_inv = time.monotonic()
                    perform_detached_investigation(
                        db.get_bind(), plant_id=plant_id, case_id=case_obj.id, now_utc=datetime.now(timezone.utc), allow_llm=False,
                    )
                    inv_ms = round((time.monotonic() - t_inv) * 1000.0, 2)

                pg_conns = int(
                    db.scalar(
                        text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")
                    ) or 0
                )

            worker_eps = round(tier_n / work_sec, 2)
            tier_results.append({
                "tier_events": tier_n,
                "ingest_elapsed_s": round(ingest_sec, 3),
                "ingest_throughput_eps": round(tier_n / ingest_sec, 2),
                "worker_elapsed_s": round(work_sec, 3),
                "worker_throughput_eps": worker_eps,
                "benchmark_target_eps": benchmark_target_eps,
                "target_200_eps_met": worker_eps >= benchmark_target_eps,
                "peak_queue_depth": peak_queue_depth,
                "succeeded_jobs": sum(1 for j in jobs if j.status == "succeeded"),
                "failed_terminal_jobs": sum(1 for j in jobs if j.status == "failed_terminal"),
                "event_to_case_latency_ms": {
                    "p50": _percentile(latencies_ms, 50),
                    "p95": _percentile(latencies_ms, 95),
                    "max": _percentile(latencies_ms, 100),
                },
                "investigation_latency_ms": inv_ms,
                "duplicate_side_effects_count": (case_count_after_dup - case_count_before_dup) + dup_created,
                "safety_and_audit_events_count": int(audit_alerts),
                "pg_stat_activity_connections_observed": pg_conns,
            })

        return {
            "benchmark": "wp08_event_ingest_load_resilience",
            "synthetic": True,
            "environment": {
                "python_version": platform.python_version(),
                "platform": platform.platform(),
                "cpu_count": os.cpu_count(),
                "worker_concurrency": concurrency,
                "database_role_mode": "postgresql_rls_worker",
            },
            "tiers": tier_results,
        }
    finally:
        queue_mod.SessionLocal = orig_session_local


def main() -> int:
    parser = argparse.ArgumentParser(description="SmartPlant WP-08 PostgreSQL worker load benchmark")
    parser.add_argument("--tiers", nargs="+", type=int, default=[20, 60, 120])
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args()

    from app.db.session import engine as default_engine
    from sqlalchemy.orm import sessionmaker

    worker_factory = sessionmaker(
        bind=default_engine, expire_on_commit=False, autoflush=False, info={"system_database_session": True},
    )
    report = run_load_benchmark(worker_factory, tiers=tuple(args.tiers), concurrency=args.concurrency)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
