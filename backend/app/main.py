from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.logging_config import configure_logging
from app.db.session import SessionLocal, engine
from app.models import Plant, SimulationRun
from app.seed.seeder import seed_plant_data
from app.services.config_service import MissingPlantConfiguration
from app.services.event_bus import live_bus, prune_live_stream_outbox
from app.services.event_ingest_queue import (
    drain_ingest_queue_once,
    release_worker_leases,
    upsert_worker_heartbeat,
)
from app.services.followthrough import run_followthrough_sweep
from app.services.notification_delivery import deliver_notification_batch
from app.services.cmms_delivery import deliver_cmms_work_request_batch
from app.services.opcua_collector import poll_one_due_opcua_connector
from app.services.replay_service import tick_live_stream

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger("smartplant.app")

_TICKER_ADVISORY_LOCK_KEY = 88421001


def _run_live_tick_sync() -> None:
    with SessionLocal() as db:
        got_lock = db.scalar(text(f"SELECT pg_try_advisory_xact_lock({_TICKER_ADVISORY_LOCK_KEY})"))
        if not got_lock:
            return
        active_sims = db.scalars(
            select(SimulationRun)
            .join(Plant, Plant.id == SimulationRun.plant_id)
            .where(SimulationRun.live_stream_active.is_(True), Plant.is_synthetic.is_(True))
        ).all()
        for sim in active_sims:
            tick_live_stream(db, plant_id=sim.plant_id)


async def _live_stream_loop() -> None:
    """
    Background synthetic telemetry ticker (demo-only, single-worker advisory locked).
    Runs DB work on a worker thread so FastAPI's event loop stays non-blocking.
    """
    consecutive_failures = 0
    while True:
        await asyncio.sleep(5)
        try:
            await asyncio.to_thread(_run_live_tick_sync)
            consecutive_failures = 0
        except Exception as exc:
            consecutive_failures += 1
            logger.warning(
                "Live stream ticker iteration failed (count=%d, error_type=%s)",
                consecutive_failures,
                type(exc).__name__,
            )


async def _opcua_collector_loop() -> None:
    """Poll explicitly configured OPC UA connectors without blocking the FastAPI event loop."""
    consecutive_failures = 0
    while True:
        try:
            await asyncio.to_thread(poll_one_due_opcua_connector)
            consecutive_failures = 0
        except Exception as exc:
            consecutive_failures += 1
            logger.warning(
                "OPC UA collector iteration failed (count=%d, error_type=%s)",
                consecutive_failures,
                type(exc).__name__,
            )
        await asyncio.sleep(min(5.0, max(1.0, float(consecutive_failures))))


def _prune_outbox_sync() -> int:
    with SessionLocal() as db:
        res = prune_live_stream_outbox(db)
        return int(res.get("pruned_rows") or 0)


async def _event_ingest_worker_loop() -> None:
    """
    Optional in-process EventIngestJob consumer for local/demo (PROCESS_ROLE=all).
    Reuses the exact PostgreSQL queue claim/retry/heartbeat/lease-release primitives as app.worker.
    Disabled when PROCESS_ROLE=web in production deployments with dedicated worker processes.
    """
    worker_id = settings.resolved_worker_id("inproc")
    consecutive_failures = 0
    last_prune_mono = time.monotonic()
    last_followthrough_mono = 0.0
    last_notification_mono = 0.0
    last_cmms_mono = 0.0
    try:
        await asyncio.to_thread(
            upsert_worker_heartbeat,
            worker_id=worker_id,
            process_role="in_process",
            status="running",
            concurrency=1,
            poll_interval_seconds=settings.worker_poll_interval_seconds,
            lease_seconds=settings.worker_lease_seconds,
            max_attempts=settings.worker_max_attempts,
        )
        while True:
            try:
                processed, failed = await asyncio.to_thread(
                    drain_ingest_queue_once,
                    worker_id=worker_id,
                    batch_limit=settings.worker_batch_limit,
                    lease_seconds=settings.worker_lease_seconds,
                )
                await asyncio.to_thread(
                    upsert_worker_heartbeat,
                    worker_id=worker_id,
                    process_role="in_process",
                    status="running",
                    concurrency=1,
                    poll_interval_seconds=settings.worker_poll_interval_seconds,
                    lease_seconds=settings.worker_lease_seconds,
                    max_attempts=settings.worker_max_attempts,
                    jobs_processed_delta=processed,
                    jobs_failed_delta=failed,
                )
                now_mono = time.monotonic()
                if (now_mono - last_followthrough_mono) >= 15:
                    await asyncio.to_thread(run_followthrough_sweep)
                    last_followthrough_mono = now_mono
                if (now_mono - last_notification_mono) >= 2:
                    await asyncio.to_thread(deliver_notification_batch)
                    last_notification_mono = now_mono
                if (now_mono - last_cmms_mono) >= 2:
                    await asyncio.to_thread(deliver_cmms_work_request_batch)
                    last_cmms_mono = now_mono
                if (now_mono - last_prune_mono) >= settings.outbox_prune_interval_seconds:
                    await asyncio.to_thread(_prune_outbox_sync)
                    last_prune_mono = now_mono
                consecutive_failures = 0
                await asyncio.sleep(0.1 if processed > 0 else settings.worker_poll_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_failures += 1
                logger.warning(
                    "In-process event ingest worker iteration failed (count=%d, error_type=%s)",
                    consecutive_failures,
                    type(exc).__name__,
                )
                await asyncio.sleep(min(5.0, float(consecutive_failures)))
    finally:
        with suppress(Exception):
            await asyncio.to_thread(
                release_worker_leases,
                worker_id=worker_id,
                reason="in_process_worker_shutdown",
            )
            await asyncio.to_thread(
                upsert_worker_heartbeat,
                worker_id=worker_id,
                process_role="in_process",
                status="stopped",
                concurrency=1,
                poll_interval_seconds=settings.worker_poll_interval_seconds,
                lease_seconds=settings.worker_lease_seconds,
                max_attempts=settings.worker_max_attempts,
            )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.migration_mode:
        raise RuntimeError("MIGRATION_MODE is reserved for Alembic; SmartPlant API startup is disabled.")
    if settings.process_role == "worker":
        raise RuntimeError(
            "FastAPI cannot start with PROCESS_ROLE=worker; use PROCESS_ROLE=web or all, or run 'python -m app.worker'."
        )
    if settings.app_env != "production" and settings.process_role == "all":
        with SessionLocal() as db:
            seed_plant_data(db)

    live_bus.start_listener(asyncio.get_running_loop())

    ticker_task: asyncio.Task | None = None
    ingest_worker_task: asyncio.Task | None = None
    opcua_collector_task: asyncio.Task | None = None

    if settings.live_ticker_enabled:
        ticker_task = asyncio.create_task(_live_stream_loop())
    else:
        logger.info("Synthetic live-stream ticker disabled (PROCESS_ROLE=%s).", settings.process_role)

    if settings.in_process_worker_enabled:
        ingest_worker_task = asyncio.create_task(_event_ingest_worker_loop())
        opcua_collector_task = asyncio.create_task(_opcua_collector_loop())
    else:
        logger.info("In-process EventIngestJob worker disabled (PROCESS_ROLE=%s); expecting dedicated worker.", settings.process_role)

    logger.info(
        "SmartPlant AI API started (process_role=%s, in_process_worker=%s, live_ticker=%s, advisory_only=True, synthetic_demo=True)",
        settings.process_role,
        settings.in_process_worker_enabled,
        settings.live_ticker_enabled,
    )
    try:
        yield
    finally:
        for task in (ticker_task, ingest_worker_task, opcua_collector_task):
            if task is not None:
                task.cancel()
        for task in (ticker_task, ingest_worker_task, opcua_collector_task):
            if task is not None:
                with suppress(asyncio.CancelledError):
                    await task
        live_bus.stop_listener()
        engine.dispose()
        logger.info("SmartPlant AI API stopped")


app = FastAPI(
    title="SmartPlant AI API",
    version="0.2.0",
    description=(
        "Advisory-only agentic manufacturing operations backend (synthetic demo). "
        "Connects Utilities, Energy, Workforce, and EHS into one unified case and recovery workflow."
    ),
    lifespan=lifespan,
)


@app.exception_handler(Exception)
async def safe_unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "An internal error occurred while processing the advisory request.",
            "advisory_only": True,
        },
    )

@app.exception_handler(MissingPlantConfiguration)
async def plant_configuration_required(_request: Request, exc: MissingPlantConfiguration) -> JSONResponse:
    return JSONResponse(status_code=409, content={
        "detail": str(exc), "status": "configuration_required", "missing_key": exc.key,
    })


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix="/api/v1")
