"""Outbound-only HTTPS uploader flushing buffered telemetry with service-token auth and idempotency keys."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from smartplant_edge.buffer import OfflineTelemetryBuffer
from smartplant_edge.sources import CollectedPoint


class OutboundEdgeClient:
    def __init__(
        self,
        *,
        api_base_url: str,
        plant_id: str,
        service_token: str,
        buffer: OfflineTelemetryBuffer,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.plant_id = plant_id
        self.service_token = service_token
        self.buffer = buffer
        self.timeout_seconds = timeout_seconds

    def record_point(self, point: CollectedPoint, *, idempotency_key: str) -> bool:
        payload = {
            "sensor_id": point.sensor_id,
            "values": [point.value],
            "quality_flag": point.quality_flag,
            "source_ts_utc": point.observed_at_utc.astimezone(timezone.utc).isoformat(),
            "idempotency_key": idempotency_key,
            "source_id": f"edge-{point.source_protocol}",
        }
        return self.buffer.enqueue(
            idempotency_key=idempotency_key,
            endpoint_path="/api/v1/events/utility",
            payload=payload,
            created_at_utc=datetime.now(timezone.utc).isoformat(),
        )

    def flush(self, *, limit: int = 50, transport: httpx.BaseTransport | None = None) -> dict[str, int]:
        headers = {
            "X-Plant-Id": self.plant_id,
            "X-Service-Token": self.service_token,
            "Content-Type": "application/json",
        }
        sent = 0
        deferred = 0
        with httpx.Client(
            base_url=self.api_base_url,
            timeout=self.timeout_seconds,
            follow_redirects=False,
            transport=transport,
        ) as client:
            for item in self.buffer.peek_batch(limit=limit):
                try:
                    resp = client.post(item["endpoint_path"], json=item["payload"], headers=headers)
                    if resp.status_code in {200, 202, 409}:
                        self.buffer.ack(item["id"])
                        sent += 1
                    else:
                        self.buffer.mark_retry(item["id"])
                        deferred += 1
                except httpx.HTTPError:
                    self.buffer.mark_retry(item["id"])
                    deferred += 1
        return {"sent": sent, "deferred": deferred, "remaining_buffered": self.buffer.pending_count()}
