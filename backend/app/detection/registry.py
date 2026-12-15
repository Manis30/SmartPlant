from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class DetectionCandidate:
    detector_code: str
    source_domain: str
    signal_type: str
    plant_id: str
    occurred_at_utc: datetime
    evidence: dict[str, Any]
    quality: str
    synthetic: bool


class Detector(Protocol):
    code: str

    def detect(self, *, plant_id: str, payload: dict[str, Any], now_utc: datetime) -> tuple[DetectionCandidate, ...]: ...


class DetectorRegistry:
    def __init__(self) -> None:
        self._detectors: dict[str, Detector] = {}

    def register(self, detector: Detector) -> None:
        if detector.code in self._detectors:
            raise ValueError(f"Detector already registered: {detector.code}")
        self._detectors[detector.code] = detector

    def get(self, code: str) -> Detector:
        try:
            return self._detectors[code]
        except KeyError as exc:
            raise KeyError(f"Unknown detector: {code}") from exc

    def codes(self) -> tuple[str, ...]:
        return tuple(sorted(self._detectors))


detector_registry = DetectorRegistry()
