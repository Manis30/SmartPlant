from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

from sqlalchemy import text

from app.core.config import get_settings
from app.core.logging_config import configure_logging
from app.db.session import SessionLocal, engine
from app.services.event_bus import prune_live_stream_outbox
from app.services.event_ingest_queue import (
    claim_next_ingest_job,
    drain_ingest_queue_once,
    get_worker_health_summary,
    process_claimed_ingest_job,
    release_worker_leases,
    upsert_worker_heartbeat,
)
from app.services.followthrough import run_followthrough_sweep
from app.services.notification_delivery import deliver_notification_batch
from app.services.cmms_delivery import deliver_cmms_work_request_batch
from app.services.opcua_collector import poll_one_due_opcua_connector
from app.services.proactive_workflows import run_proactive_workflows_sweep

logger = logging.getLogger("smartplant.worker")


def run_prune_outbox() -> int:
    """Run one bounded, advisory-locked LiveStreamOutbox pruning pass and exit."""
    settings = get_settings()
    configure_logging(settings.log_level)
    try:
        with SessionLocal() as db:
            res = prune_live_stream_outbox(db)
        logger.info(
            "Outbox prune finished (acquired_lock=%s, pruned_rows=%d)",
            res["acquired_lock"],
            res["pruned_rows"],
        )
        return 0
    finally:
        engine.dispose()


def run_healthcheck() -> int:
    """Sanitized CLI healthcheck verifying config, PostgreSQL connectivity, and active worker heartbeat."""
    settings = get_settings()
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
            summary = get_worker_health_summary(db)
        logger.info(
            "Worker healthcheck passed (active_workers=%d, process_role=%s)",
            summary["active_workers"],
            settings.process_role,
        )
        return 0 if summary["active_workers"] > 0 else 1
    except Exception as exc:
        logger.error("Worker healthcheck failed (error_type=%s)", type(exc).__name__)
        return 1
    finally:
        engine.dispose()


def run_worker(*, once: bool = False) -> int:
    """
    Dedicated standalone PostgreSQL EventIngestJob worker entrypoint.

    - Multi-worker safe via SELECT ... FOR UPDATE SKIP LOCKED + lease expiration.
    - Graceful shutdown on SIGINT/SIGTERM: stops claiming new jobs immediately,
      waits up to worker_shutdown_grace_seconds for active jobs, releases remaining leases cleanly,
      updates WorkerHeartbeat, and disposes pooled DB connections.
    - Intentionally does NOT run FastAPI HTTP server or the synthetic live-stream ticker.
    - Claims configured read-only OPC UA connector polls independently from the event queue.
    """
    settings = get_settings()
    configure_logging(settings.log_level)
    if not settings.dedicated_worker_enabled and not once:
        logger.error(
            "Dedicated worker loop refused because PROCESS_ROLE=%s; set PROCESS_ROLE=worker (or all for local dev).",
            settings.process_role,
        )
        return 1
    worker_id = settings.resolved_worker_id("worker")

    if once:
        logger.info("Starting one-shot EventIngestJob drain (worker_id=%s)", worker_id)
        try:
            upsert_worker_heartbeat(
                worker_id=worker_id,
                process_role="worker",
                status="running",
                concurrency=1,
                poll_interval_seconds=settings.worker_poll_interval_seconds,
                lease_seconds=settings.worker_lease_seconds,
                max_attempts=settings.worker_max_attempts,
            )
            processed, failed = drain_ingest_queue_once(
                worker_id=worker_id,
                batch_limit=settings.worker_batch_limit,
                lease_seconds=settings.worker_lease_seconds,
            )
            upsert_worker_heartbeat(
                worker_id=worker_id,
                process_role="worker",
                status="stopped",
                concurrency=1,
                poll_interval_seconds=settings.worker_poll_interval_seconds,
                lease_seconds=settings.worker_lease_seconds,
                max_attempts=settings.worker_max_attempts,
                jobs_processed_delta=processed,
                jobs_failed_delta=failed,
            )
            logger.info("One-shot drain completed (processed=%d, failed=%d)", processed, failed)
            return 0
        finally:
            engine.dispose()

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        if not stop_event.is_set():
            logger.info("Received signal %d; draining worker '%s' cleanly.", signum, worker_id)
            stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "Starting dedicated EventIngestJob worker (worker_id=%s, concurrency=%d, poll_s=%.2f, lease_s=%d, max_attempts=%d)",
        worker_id,
        settings.worker_concurrency,
        settings.worker_poll_interval_seconds,
        settings.worker_lease_seconds,
        settings.worker_max_attempts,
    )

    in_flight: dict[Future[dict], str] = {}
    last_hb_monotonic = 0.0
    last_prune_monotonic = time.monotonic()
    last_followthrough_monotonic = 0.0
    last_error_cat: str | None = None
    opcua_future: Future[bool] | None = None
    last_opcua_scan_monotonic = 0.0
    notification_future: Future[int] | None = None
    last_notification_scan_monotonic = 0.0
    cmms_future: Future[int] | None = None
    last_cmms_scan_monotonic = 0.0

    try:
        upsert_worker_heartbeat(
            worker_id=worker_id,
            process_role="worker",
            status="running",
            concurrency=settings.worker_concurrency,
            poll_interval_seconds=settings.worker_poll_interval_seconds,
            lease_seconds=settings.worker_lease_seconds,
            max_attempts=settings.worker_max_attempts,
        )
        last_hb_monotonic = time.monotonic()

        with ThreadPoolExecutor(max_workers=settings.worker_concurrency, thread_name_prefix="ingest-exec") as executor, ThreadPoolExecutor(max_workers=1, thread_name_prefix="opcua-read") as opcua_executor, ThreadPoolExecutor(max_workers=1, thread_name_prefix="notification-send") as notification_executor, ThreadPoolExecutor(max_workers=1, thread_name_prefix="cmms-send") as cmms_executor:
            while not stop_event.is_set():
                done_processed = 0
                done_failed = 0

                for fut in [f for f in list(in_flight) if f.done()]:
                    in_flight.pop(fut, None)
                    done_processed += 1
                    try:
                        res = fut.result()
                        if res.get("status") in {"failed_terminal", "retrying"}:
                            done_failed += 1
                            last_error_cat = res.get("error_category") or last_error_cat
                    except Exception as exc:
                        done_failed += 1
                        last_error_cat = type(exc).__name__

                claimed_any = False
                capacity = settings.worker_concurrency - len(in_flight)

                if opcua_future is not None and opcua_future.done():
                    try:
                        opcua_future.result()
                    except Exception as exc:
                        last_error_cat = type(exc).__name__
                        logger.warning("OPC UA collector task failed (error_type=%s)", type(exc).__name__)
                    opcua_future = None
                now_mono = time.monotonic()
                if opcua_future is None and (now_mono - last_opcua_scan_monotonic) >= max(1.0, settings.worker_poll_interval_seconds):
                    opcua_future = opcua_executor.submit(poll_one_due_opcua_connector)
                    last_opcua_scan_monotonic = now_mono
                if notification_future is not None and notification_future.done():
                    try:
                        notification_future.result()
                    except Exception as exc:
                        logger.warning("Notification delivery worker failed (error_type=%s)", type(exc).__name__)
                    notification_future = None
                if notification_future is None and (now_mono - last_notification_scan_monotonic) >= max(1.0, settings.worker_poll_interval_seconds):
                    notification_future = notification_executor.submit(deliver_notification_batch)
                    last_notification_scan_monotonic = now_mono
                if cmms_future is not None and cmms_future.done():
                    try:
                        cmms_future.result()
                    except Exception as exc:
                        logger.warning("CMMS delivery worker failed (error_type=%s)", type(exc).__name__)
                    cmms_future = None
                if cmms_future is None and (now_mono - last_cmms_scan_monotonic) >= max(1.0, settings.worker_poll_interval_seconds):
                    cmms_future = cmms_executor.submit(deliver_cmms_work_request_batch)
                    last_cmms_scan_monotonic = now_mono

                for _ in range(max(0, capacity)):
                    if stop_event.is_set():
                        break
                    try:
                        with SessionLocal() as claim_db:
                            job, hit_terminal = claim_next_ingest_job(
                                claim_db,
                                worker_id=worker_id,
                                lease_seconds=settings.worker_lease_seconds,
                            )
                        if hit_terminal:
                            done_processed += 1
                            done_failed += 1
                            claimed_any = True
                            continue
                        if not job:
                            break
                        fut = executor.submit(process_claimed_ingest_job, job.id, worker_id=worker_id)
                        in_flight[fut] = job.id
                        claimed_any = True
                    except Exception as exc:
                        last_error_cat = type(exc).__name__
                        logger.warning("Worker claim error (worker_id=%s, error_type=%s)", worker_id, type(exc).__name__)
                        break

                now_mono = time.monotonic()
                if (now_mono - last_followthrough_monotonic) >= 15:
                    try:
                        swept_plants = run_followthrough_sweep()
                        if swept_plants:
                            logger.info("Follow-through sweep completed (plants=%d).", swept_plants)
                        with SessionLocal() as brief_db:
                            run_proactive_workflows_sweep(brief_db)
                            brief_db.commit()
                        last_followthrough_monotonic = now_mono
                    except Exception as exc:
                        last_error_cat = type(exc).__name__
                        logger.warning("Follow-through sweep failed (error_type=%s)", type(exc).__name__)
                if done_processed > 0 or (now_mono - last_hb_monotonic) >= settings.worker_heartbeat_interval_seconds:
                    try:
                        upsert_worker_heartbeat(
                            worker_id=worker_id,
                            process_role="worker",
                            status="running",
                            concurrency=settings.worker_concurrency,
                            poll_interval_seconds=settings.worker_poll_interval_seconds,
                            lease_seconds=settings.worker_lease_seconds,
                            max_attempts=settings.worker_max_attempts,
                            jobs_processed_delta=done_processed,
                            jobs_failed_delta=done_failed,
                            last_error_category=last_error_cat,
                        )
                        last_hb_monotonic = now_mono
                    except Exception as exc:
                        logger.warning("Heartbeat update failed (error_type=%s)", type(exc).__name__)

                if (now_mono - last_prune_monotonic) >= settings.outbox_prune_interval_seconds:
                    try:
                        with SessionLocal() as prune_db:
                            prune_res = prune_live_stream_outbox(prune_db)
                        if prune_res.get("pruned_rows"):
                            logger.info("Pruned %d expired live_stream_outbox row(s).", prune_res["pruned_rows"])
                        last_prune_monotonic = now_mono
                    except Exception as exc:
                        logger.warning("Outbox prune skipped (error_type=%s)", type(exc).__name__)
                        last_prune_monotonic = now_mono

                if not claimed_any and not in_flight:
                    stop_event.wait(settings.worker_poll_interval_seconds)
                elif not claimed_any:
                    stop_event.wait(min(0.25, settings.worker_poll_interval_seconds))

            # Graceful drain: stop claiming new jobs, wait up to grace window for active futures
            try:
                upsert_worker_heartbeat(
                    worker_id=worker_id,
                    process_role="worker",
                    status="draining",
                    concurrency=settings.worker_concurrency,
                    poll_interval_seconds=settings.worker_poll_interval_seconds,
                    lease_seconds=settings.worker_lease_seconds,
                    max_attempts=settings.worker_max_attempts,
                )
            except Exception:
                pass

            deadline = time.monotonic() + settings.worker_shutdown_grace_seconds
            final_processed = 0
            final_failed = 0
            while in_flight and time.monotonic() < deadline:
                for fut in [f for f in list(in_flight) if f.done()]:
                    in_flight.pop(fut, None)
                    final_processed += 1
                    try:
                        res = fut.result()
                        if res.get("status") in {"failed_terminal", "retrying"}:
                            final_failed += 1
                    except Exception:
                        final_failed += 1
                if in_flight:
                    time.sleep(0.1)

            unfinished_ids = list(in_flight.values())
            released = release_worker_leases(
                worker_id=worker_id,
                job_ids=unfinished_ids or None,
                reason="worker_graceful_shutdown",
            )
            if released:
                logger.info("Released %d unfinished lease(s) during graceful shutdown.", released)

            upsert_worker_heartbeat(
                worker_id=worker_id,
                process_role="worker",
                status="stopped",
                concurrency=settings.worker_concurrency,
                poll_interval_seconds=settings.worker_poll_interval_seconds,
                lease_seconds=settings.worker_lease_seconds,
                max_attempts=settings.worker_max_attempts,
                jobs_processed_delta=final_processed,
                jobs_failed_delta=final_failed,
            )
            logger.info("Worker '%s' stopped cleanly.", worker_id)
    finally:
        engine.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    if settings.migration_mode:
        logger.error("MIGRATION_MODE is reserved for Alembic; worker startup is disabled.")
        return 1
    parser = argparse.ArgumentParser(description="SmartPlant AI PostgreSQL EventIngestJob Worker")
    parser.add_argument("--once", action="store_true", help="Process ready/recovered jobs once and exit.")
    parser.add_argument("--healthcheck", action="store_true", help="Verify DB connectivity and active worker heartbeat.")
    parser.add_argument("--prune-outbox", action="store_true", help="Run one bounded LiveStreamOutbox retention prune pass and exit.")
    args = parser.parse_args(argv)
    if args.healthcheck:
        return run_healthcheck()
    if args.prune_outbox:
        return run_prune_outbox()
    return run_worker(once=args.once)


if __name__ == "__main__":
    sys.exit(main())
