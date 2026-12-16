from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from typing import Any


class OpcUaHistorianAdapter:
    """Read-only OPC UA value reader. This adapter never invokes writes or server methods."""

    def __init__(self, connector: Any) -> None:
        self.connector = connector

    @staticmethod
    def _field(tag: Any, name: str, default: Any = None) -> Any:
        return tag.get(name, default) if isinstance(tag, dict) else getattr(tag, name, default)

    def fetch_latest_readings(self, plant_id: str, tags: list[Any]) -> list[dict[str, Any]]:
        try:
            from asyncua.sync import Client
        except ImportError as exc:
            raise RuntimeError("OPC UA support is optional; install smartplant-backend[ot].") from exc

        endpoint = self.connector.endpoint_url
        client = Client(endpoint, timeout=self.connector.timeout_seconds)
        if self.connector.client_certificate_env_var:
            cert = os.environ.get(self.connector.client_certificate_env_var, "").strip()
            private_key = os.environ.get(self.connector.private_key_env_var or "", "").strip()
            server_cert = os.environ.get(self.connector.server_certificate_env_var or "", "").strip()
            if not cert or not private_key or not server_cert:
                raise RuntimeError("OPC UA certificate environment references are not fully configured.")
            security = (
                f"{self.connector.security_policy},{self.connector.security_mode},"
                f"{cert},{private_key},{server_cert}"
            )
            client.set_security_string(security)

        if self.connector.username_env_var:
            username = os.environ.get(self.connector.username_env_var, "")
            password = os.environ.get(self.connector.password_env_var or "", "")
            if not username or not password:
                raise RuntimeError("OPC UA credential environment references are not fully configured.")
            client.set_user(username)
            client.set_password(password)

        results: list[dict[str, Any]] = []
        with client:
            nodes = [client.get_node(self._field(tag, "source_address")) for tag in tags]
            try:
                data_values = client.read_attributes(nodes)
            except Exception as exc:
                category = type(exc).__name__.lower()[:64]
                return [
                    {
                        "sensor_id": self._field(tag, "id"),
                        "asset_id": self._field(tag, "asset_id"),
                        "line_id": self._field(tag, "line_id"),
                        "source_address": self._field(tag, "source_address"),
                        "ts_utc": datetime.now(timezone.utc),
                        "value": None,
                        "unit": self._field(tag, "unit"),
                        "quality_flag": "comms_loss",
                        "error_category": category,
                    }
                    for tag in tags
                ]
            for tag, data_value in zip(tags, data_values, strict=True):
                try:
                    node_id = self._field(tag, "source_address")
                    status_code = data_value.StatusCode
                    source_ts = data_value.SourceTimestamp
                    receipt_ts = datetime.now(timezone.utc)
                    has_source_timestamp = source_ts is not None
                    source_ts = source_ts or receipt_ts
                    if source_ts.tzinfo is None:
                        source_ts = source_ts.replace(tzinfo=timezone.utc)
                    variant = data_value.Value
                    raw_value = variant.Value if variant is not None else None
                    numeric_value: float | None = None
                    quality_flag = "good"
                    if status_code is None or not status_code.is_good():
                        quality_flag = "comms_loss"
                    elif not has_source_timestamp:
                        quality_flag = "missing"
                    elif raw_value is None or isinstance(raw_value, bool):
                        quality_flag = "out_of_range"
                    else:
                        try:
                            numeric_value = float(raw_value) * float(self._field(tag, "scale_factor", 1.0) or 1.0)
                        except (TypeError, ValueError, OverflowError):
                            quality_flag = "out_of_range"
                        if numeric_value is not None and not math.isfinite(numeric_value):
                            numeric_value = None
                            quality_flag = "out_of_range"
                        elif numeric_value is not None and (
                            (self._field(tag, "lo_limit") is not None and numeric_value < self._field(tag, "lo_limit"))
                            or (self._field(tag, "hi_limit") is not None and numeric_value > self._field(tag, "hi_limit"))
                        ):
                            quality_flag = "out_of_range"
                    results.append(
                        {
                            "sensor_id": self._field(tag, "id"),
                            "asset_id": self._field(tag, "asset_id"),
                            "line_id": self._field(tag, "line_id"),
                            "source_address": node_id,
                            "ts_utc": source_ts,
                            "value": numeric_value,
                            "unit": self._field(tag, "unit"),
                            "quality_flag": quality_flag,
                            "status_code": getattr(status_code, "name", None),
                        }
                    )
                except Exception as exc:
                    results.append(
                        {
                            "sensor_id": self._field(tag, "id"),
                            "asset_id": self._field(tag, "asset_id"),
                            "line_id": self._field(tag, "line_id"),
                            "source_address": self._field(tag, "source_address"),
                            "ts_utc": datetime.now(timezone.utc),
                            "value": None,
                            "unit": self._field(tag, "unit"),
                            "quality_flag": "comms_loss",
                            "error_category": type(exc).__name__.lower()[:64],
                        }
                    )
        return results
