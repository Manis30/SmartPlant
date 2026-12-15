from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg
from sqlalchemy import delete, event as sa_event, func, or_, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.models.plant import Plant
from app.models.telemetry import LiveStreamOutbox, LiveStreamWatermark

logger = logging.getLogger("smartplant.event_bus")

LIVE_NOTIFY_CHANNEL = "smartplant_live_events"
MAX_STREAM_SUBSCRIBERS = 500
_OUTBOX_PRUNE_LOCK_KEY = 88421002

_FORBIDDEN_PAYLOAD_MARKERS = (
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "credential",
    "email",
    "phone",
    "address",
    "gender",
    "chain_of_thought",
    "raw_reasoning",
    "llm_narrative",
    "system_prompt",
    "prompt",
    "employee_name",
    "person_name",
)


def _psycopg_dsn_from_sqlalchemy(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return "postgresql://" + url[len("postgresql+psycopg://") :]
    if url.startswith("postgresql+psycopg2://"):
        return "postgresql://" + url[len("postgresql+psycopg2://") :]
    return url


def _is_forbidden_key(key: str) -> bool:
    lowered = key.strip().lower()
    return any(marker in lowered for marker in _FORBIDDEN_PAYLOAD_MARKERS)


def _sanitize_value(val: Any, depth: int = 0) -> Any:
    if depth > 4:
        return None
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        lowered = val.lower()
        for bad in ("ddci", "developer-token", "bearer ", "chain-of-thought"):
            if bad in lowered:
                return "[redacted]"
        return val[:500]
    if isinstance(val, dict):
        cleaned: dict[str, Any] = {}
        for k, v in list(val.items())[:40]:
            k_str = str(k)
            if _is_forbidden_key(k_str):
                continue
            cleaned[k_str] = _sanitize_value(v, depth + 1)
        return cleaned
    if isinstance(val, (list, tuple)):
        return [_sanitize_value(item, depth + 1) for item in list(val)[:40]]
    return str(val)[:500]


def sanitize_stream_payload(data: dict[str, Any] | None) -> dict[str, Any]:
    """Strip credentials, employee-sensitive PII, and raw model reasoning before storing/streaming."""
    if not isinstance(data, dict):
        return {}
    out = _sanitize_value(data, 0)
    return out if isinstance(out, dict) else {}


@dataclass(eq=False)
class ClientSubscription:
    """Lightweight per-client wakeup signal; avoids unbounded in-memory payload queues."""

    plant_id: str
    event: asyncio.Event


class LiveEventBus:
    """
    Cross-process SSE delivery bus backed by PostgreSQL LiveStreamOutbox + LISTEN/NOTIFY.

    - Business transactions persist LiveStreamOutbox + pg_notify() atomically in the same DB commit.
    - LISTEN/NOTIFY acts strictly as a low-latency wake-up signal across API replicas.
    - Each SSE client reads ordered, plant-scoped rows using its monotonic Last-Event-ID cursor.
    """

    def __init__(self) -> None:
        self._waiters: set[ClientSubscription] = set()
        self._waiters_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listener_stop = threading.Event()
        self._listener_thread: threading.Thread | None = None

    def register_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, *, plant_id: str) -> ClientSubscription:
        sub = ClientSubscription(plant_id=plant_id, event=asyncio.Event())
        with self._waiters_lock:
            if len(self._waiters) >= MAX_STREAM_SUBSCRIBERS:
                raise RuntimeError("Live stream subscriber capacity reached; try again shortly.")
            self._waiters.add(sub)
        return sub

    def unsubscribe(self, sub: ClientSubscription) -> None:
        with self._waiters_lock:
            self._waiters.discard(sub)

    def notify_waiters(self, plant_id: str | None = None) -> None:
        with self._waiters_lock:
            targets = [s for s in self._waiters if plant_id is None or s.plant_id == plant_id]
        loop = self._loop
        for sub in targets:
            if loop and loop.is_running():
                try:
                    loop.call_soon_threadsafe(sub.event.set)
                except RuntimeError:
                    pass
            else:
                sub.event.set()

    def emit_durable(
        self,
        db: Session,
        *,
        event_type: str,
        data: dict[str, Any],
        plant_id: str | None = None,
        case_id: str | None = None,
        source_event_id: str | None = None,
        audit_event_id: int | None = None,
        ingest_job_id: str | None = None,
    ) -> LiveStreamOutbox:
        """
        Persist an outbox event AND schedule pg_notify inside the caller's open DB transaction.
        Committed atomically with the business update; discarded cleanly if rolled back.
        """
        resolved_plant = str(plant_id or data.get("plant_id") or "PL-01").strip()[:32]
        safe_payload = sanitize_stream_payload(data)
        resolved_case_id = case_id or (str(safe_payload["case_id"]) if safe_payload.get("case_id") else None)
        row = LiveStreamOutbox(
            plant_id=resolved_plant,
            event_type=str(event_type)[:48],
            case_id=resolved_case_id,
            source_event_id=source_event_id,
            audit_event_id=audit_event_id,
            ingest_job_id=ingest_job_id,
            payload=safe_payload,
            created_at_utc=utcnow(),
        )
        db.add(row)
        db.flush()
        if resolved_case_id:
            from app.agentic.scheduling import GRAPH_TRIGGERS, schedule_case_graph

            if event_type in GRAPH_TRIGGERS:
                schedule_case_graph(
                    db, plant_id=resolved_plant, case_id=resolved_case_id,
                    outbox_id=row.id, trigger=event_type, now=row.created_at_utc,
                )

        wake_msg = json.dumps(
            {
                "id": row.id,
                "plant_id": resolved_plant,
                "event_type": row.event_type,
            },
            separators=(",", ":"),
        )
        db.execute(
            text("SELECT pg_notify(:chan, :payload)"),
            {"chan": LIVE_NOTIFY_CHANNEL, "payload": wake_msg},
        )
        pending_plants = db.info.setdefault("_pending_live_plants", set())
        pending_plants.add(resolved_plant)
        return row

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        """Backwards-compatible local wakeup fallback when called without a DB session."""
        plant_id = str(data.get("plant_id") or "") or None
        self.notify_waiters(plant_id)

    def start_listener(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is not None:
            self._loop = loop
        if self._listener_thread and self._listener_thread.is_alive():
            return
        self._listener_stop.clear()
        self._listener_thread = threading.Thread(
            target=self._pg_listen_loop,
            name="pg-live-listener",
            daemon=True,
        )
        self._listener_thread.start()

    def stop_listener(self) -> None:
        self._listener_stop.set()
        if self._listener_thread and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=3.0)
        self._listener_thread = None

    def _pg_listen_loop(self) -> None:
        dsn = _psycopg_dsn_from_sqlalchemy(get_settings().database_url)
        backoff_s = 1.0
        while not self._listener_stop.is_set():
            try:
                with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
                    conn.execute(f"LISTEN {LIVE_NOTIFY_CHANNEL}")
                    backoff_s = 1.0
                    # Wake all waiters upon connect/reconnect so any events missed during disconnect are replayed
                    self.notify_waiters(None)
                    while not self._listener_stop.is_set():
                        for notify in conn.notifies(timeout=2.0):
                            if self._listener_stop.is_set():
                                break
                            target_plant: str | None = None
                            try:
                                parsed = json.loads(notify.payload)
                                target_plant = parsed.get("plant_id")
                            except Exception:
                                target_plant = None
                            self.notify_waiters(target_plant)
            except Exception as exc:
                if self._listener_stop.is_set():
                    break
                logger.warning(
                    "PostgreSQL live listener disconnected (error_type=%s); retrying in %.1fs.",
                    type(exc).__name__,
                    backoff_s,
                )
                self._listener_stop.wait(backoff_s)
                backoff_s = min(5.0, backoff_s * 2.0)


live_bus = LiveEventBus()


@sa_event.listens_for(Session, "after_commit")
def _after_commit_notify_live(session: Session) -> None:
    plants = session.info.pop("_pending_live_plants", None)
    if plants:
        for pid in plants:
            live_bus.notify_waiters(pid)


@sa_event.listens_for(Session, "after_rollback")
def _after_rollback_clear_live(session: Session) -> None:
    session.info.pop("_pending_live_plants", None)


def latest_outbox_cursor(db: Session, *, plant_id: str) -> int:
    val = db.scalar(
        select(func.max(LiveStreamOutbox.id)).where(LiveStreamOutbox.plant_id == plant_id)
    )
    wm = db.get(LiveStreamWatermark, plant_id)
    return max(int(val or 0), int(wm.pruned_through_id if wm else 0))


def get_outbox_cursor_bounds(db: Session, *, plant_id: str) -> dict[str, Any]:
    """
    Return earliest retained, latest available, and pruned-through cursor bounds for one plant.
    Used to detect when a client cursor is older than retained history (`resync_required`).
    """
    agg = db.execute(
        select(
            func.min(LiveStreamOutbox.id).label("min_id"),
            func.max(LiveStreamOutbox.id).label("max_id"),
            func.count(LiveStreamOutbox.id).label("cnt"),
        ).where(LiveStreamOutbox.plant_id == plant_id)
    ).one()
    wm = db.get(LiveStreamWatermark, plant_id)
    pruned_through = int(wm.pruned_through_id) if wm else 0
    earliest_id = int(agg.min_id) if agg.min_id is not None else None
    latest_id = max(int(agg.max_id or 0), pruned_through)
    return {
        "earliest_available_cursor": earliest_id,
        "latest_available_cursor": latest_id,
        "pruned_through_cursor": pruned_through,
        "retained_count": int(agg.cnt or 0),
    }


def is_cursor_expired(bounds: dict[str, Any], *, requested_cursor: int) -> bool:
    """
    True when events strictly after `requested_cursor` for this plant have been pruned.
    Because pruning deletes strictly contiguous prefixes per plant in `id ASC` order,
    `requested_cursor == pruned_through_cursor` means the client already saw up through
    the last pruned row; `requested_cursor < pruned_through_cursor` means events were lost.
    """
    return int(requested_cursor) < int(bounds.get("pruned_through_cursor") or 0)


def build_resync_payload(
    *,
    plant_id: str,
    requested_cursor: int,
    bounds: dict[str, Any],
    is_synthetic: bool = True,
) -> dict[str, Any]:
    return {
        "type": "resync_required",
        "status": "resync_required",
        "resync_required": True,
        "plant_id": plant_id,
        "requested_cursor": int(requested_cursor),
        "earliest_available_cursor": bounds["earliest_available_cursor"],
        "latest_available_cursor": bounds["latest_available_cursor"],
        "pruned_through_cursor": bounds["pruned_through_cursor"],
        "retained_count": bounds["retained_count"],
        "reason": (
            "Requested event cursor is older than the retained live_stream_outbox window. "
            "Reload snapshot state from /api/v1/operations/board and resume from latest_available_cursor."
        ),
        "ts_utc": utcnow().isoformat(),
        "synthetic": is_synthetic,
    }


def format_resync_sse_frame(payload: dict[str, Any]) -> str:
    return f"event: resync_required\ndata: {json.dumps(payload, default=str)}\n\n"


def prune_live_stream_outbox(
    db: Session,
    *,
    retention_hours: int | None = None,
    max_rows_per_plant: int | None = None,
    batch_size: int | None = None,
    plant_id: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Bounded, concurrency-safe retention pruning for live_stream_outbox only.

    - Acquires non-blocking pg_try_advisory_xact_lock so concurrent workers/replicas never collide.
    - Deletes only strictly contiguous oldest IDs per plant (never resets BIGSERIAL sequence).
    - Updates LiveStreamWatermark atomically in the same transaction for exact cursor-expiry detection.
    - Never touches CaseEvent, EvidenceRef, SourceEvent, AuditEvent, AgentExecutionRun, or EventIngestJob.
    """
    got_lock = bool(db.scalar(text(f"SELECT pg_try_advisory_xact_lock({_OUTBOX_PRUNE_LOCK_KEY})")))
    if not got_lock:
        return {"acquired_lock": False, "pruned_rows": 0, "per_plant": {}}

    settings = get_settings()
    eff_hours = retention_hours if retention_hours is not None else settings.outbox_retention_hours
    eff_max_rows = (
        max_rows_per_plant
        if max_rows_per_plant is not None
        else settings.outbox_retention_max_rows_per_plant
    )
    eff_batch = max(1, min(5000, batch_size if batch_size is not None else settings.outbox_prune_batch_size))
    now = ensure_utc(now_utc or utcnow())
    cutoff = now - timedelta(hours=max(1, eff_hours))

    target_plants = (
        [plant_id]
        if plant_id
        else db.scalars(select(Plant.id).order_by(Plant.id.asc())).all()
    )

    total_pruned = 0
    per_plant: dict[str, Any] = {}

    for pid in target_plants:
        first_fresh_id = db.scalar(
            select(func.min(LiveStreamOutbox.id)).where(
                LiveStreamOutbox.plant_id == pid,
                LiveStreamOutbox.created_at_utc >= cutoff,
            )
        )
        retained_count = int(
            db.scalar(
                select(func.count(LiveStreamOutbox.id)).where(LiveStreamOutbox.plant_id == pid)
            )
            or 0
        )

        excess_cutoff_id: int | None = None
        if eff_max_rows >= 0 and retained_count > eff_max_rows:
            excess = retained_count - eff_max_rows
            excess_cutoff_id = db.scalar(
                select(LiveStreamOutbox.id)
                .where(LiveStreamOutbox.plant_id == pid)
                .order_by(LiveStreamOutbox.id.asc())
                .offset(excess - 1)
                .limit(1)
            )

        age_cond = (
            (LiveStreamOutbox.id < int(first_fresh_id))
            if first_fresh_id is not None
            else (LiveStreamOutbox.created_at_utc < cutoff)
        )
        prune_cond = (
            or_(age_cond, LiveStreamOutbox.id <= int(excess_cutoff_id))
            if excess_cutoff_id is not None
            else age_cond
        )

        candidate_ids = db.scalars(
            select(LiveStreamOutbox.id)
            .where(LiveStreamOutbox.plant_id == pid, prune_cond)
            .order_by(LiveStreamOutbox.id.asc())
            .limit(eff_batch)
        ).all()

        if candidate_ids:
            max_deleted_id = max(int(cid) for cid in candidate_ids)
            db.execute(delete(LiveStreamOutbox).where(LiveStreamOutbox.id.in_(candidate_ids)))
            wm = db.get(LiveStreamWatermark, pid)
            if not wm:
                wm = LiveStreamWatermark(
                    plant_id=pid,
                    pruned_through_id=max_deleted_id,
                    pruned_total=len(candidate_ids),
                    last_pruned_at_utc=now,
                    updated_at_utc=now,
                )
                db.add(wm)
            else:
                wm.pruned_through_id = max(int(wm.pruned_through_id), max_deleted_id)
                wm.pruned_total = int(wm.pruned_total) + len(candidate_ids)
                wm.last_pruned_at_utc = now
                wm.updated_at_utc = now
            total_pruned += len(candidate_ids)
            per_plant[pid] = {
                "pruned_rows": len(candidate_ids),
                "pruned_through_cursor": wm.pruned_through_id,
                "remaining_rows": max(0, retained_count - len(candidate_ids)),
            }
        else:
            wm = db.get(LiveStreamWatermark, pid)
            per_plant[pid] = {
                "pruned_rows": 0,
                "pruned_through_cursor": int(wm.pruned_through_id) if wm else 0,
                "remaining_rows": retained_count,
            }

    db.commit()
    return {
        "acquired_lock": True,
        "pruned_rows": total_pruned,
        "retention_hours": eff_hours,
        "max_rows_per_plant": eff_max_rows,
        "batch_size": eff_batch,
        "per_plant": per_plant,
    }


def fetch_outbox_events(
    db: Session,
    *,
    plant_id: str,
    after_id: int,
    limit: int = 100,
) -> list[LiveStreamOutbox]:
    safe_limit = max(1, min(100, limit))
    return list(
        db.scalars(
            select(LiveStreamOutbox)
            .where(
                LiveStreamOutbox.plant_id == plant_id,
                LiveStreamOutbox.id > max(0, int(after_id)),
            )
            .order_by(LiveStreamOutbox.id.asc())
            .limit(safe_limit)
        ).all()
    )


def serialize_outbox_item(row: LiveStreamOutbox, tz: str) -> dict[str, Any]:
    return {
        "id": row.id,
        "type": row.event_type,
        "plant_id": row.plant_id,
        "case_id": row.case_id,
        "source_event_id": row.source_event_id,
        "audit_event_id": row.audit_event_id,
        "ingest_job_id": row.ingest_job_id,
        "ts_utc": ensure_utc(row.created_at_utc).isoformat(),
        "ts_local": to_plant_local_iso(row.created_at_utc, tz),
        "data": sanitize_stream_payload(row.payload),
    }


def format_sse_frame(row: LiveStreamOutbox) -> str:
    body = json.dumps(
        {
            "id": row.id,
            "type": row.event_type,
            "plant_id": row.plant_id,
            "ts_utc": ensure_utc(row.created_at_utc).isoformat(),
            "data": sanitize_stream_payload(row.payload),
        },
        default=str,
    )
    return f"id: {row.id}\nevent: {row.event_type}\ndata: {body}\n\n"
