"""Local durable SQLite queue supporting >=1 hour disconnected telemetry buffering."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class OfflineTelemetryBuffer:
    def __init__(self, db_path: str | Path, *, max_rows: int = 100_000) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_rows = max_rows
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS buffered_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    endpoint_path TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at_utc TEXT NOT NULL
                )
                """
            )

    def enqueue(self, *, idempotency_key: str, endpoint_path: str, payload: dict[str, Any], created_at_utc: str) -> bool:
        with self._connect() as conn:
            count = int(conn.execute("SELECT COUNT(*) FROM buffered_events").fetchone()[0])
            if count >= self.max_rows:
                # Drop oldest entry deterministically to keep disk bounded
                conn.execute(
                    "DELETE FROM buffered_events WHERE id IN (SELECT id FROM buffered_events ORDER BY id ASC LIMIT 1)"
                )
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO buffered_events (idempotency_key, endpoint_path, payload_json, created_at_utc)
                VALUES (?, ?, ?, ?)
                """,
                (idempotency_key, endpoint_path, json.dumps(payload, allow_nan=False), created_at_utc),
            )
            return cur.rowcount > 0

    def peek_batch(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, idempotency_key, endpoint_path, payload_json, attempts FROM buffered_events ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": row[0],
                "idempotency_key": row[1],
                "endpoint_path": row[2],
                "payload": json.loads(row[3]),
                "attempts": row[4],
            }
            for row in rows
        ]

    def ack(self, row_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM buffered_events WHERE id = ?", (row_id,))

    def mark_retry(self, row_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE buffered_events SET attempts = attempts + 1 WHERE id = ?", (row_id,))

    def pending_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM buffered_events").fetchone()[0])
