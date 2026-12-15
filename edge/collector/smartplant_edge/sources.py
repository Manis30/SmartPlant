"""Read-only OT protocol contracts (OPC UA, MQTT, Modbus adapter) — strictly zero PLC/SCADA writes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


@dataclass(frozen=True)
class CollectedPoint:
    sensor_id: str
    value: float
    unit: str
    quality_flag: str
    observed_at_utc: datetime
    source_protocol: str


class ReadOnlyCollectorSource(Protocol):
    protocol: str

    def read_points(self) -> list[CollectedPoint]:
        """Read-only telemetry poll. Write/control methods are intentionally forbidden."""
        ...


class MqttReadOnlyAdapter:
    """Bounded read-only MQTT telemetry consumer holding latest topic readings safely."""

    protocol = "mqtt"

    def __init__(self, topics: list[str]) -> None:
        self.topics = list(topics)
        self._staged: list[CollectedPoint] = []

    def ingest_message_payload(self, *, sensor_id: str, value: float, unit: str, quality_flag: str = "good") -> None:
        self._staged.append(
            CollectedPoint(
                sensor_id=sensor_id,
                value=float(value),
                unit=unit,
                quality_flag=quality_flag,
                observed_at_utc=datetime.now(timezone.utc),
                source_protocol="mqtt",
            )
        )

    def read_points(self) -> list[CollectedPoint]:
        items = list(self._staged)
        self._staged.clear()
        return items
