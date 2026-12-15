"""Deterministic evidence-completeness confidence, not a probability estimate."""
from __future__ import annotations

from typing import Any


def derive_confidence(inputs: list[dict[str, Any]], *, is_synthetic: bool = False) -> tuple[float | None, str]:
    """Return measured-input completeness multiplied by evidence quality.

    Each input may contain ``measured`` and ``quality``. Missing required inputs
    return ``None`` so callers cannot present an unavailable value as calibrated.
    """
    if not inputs:
        return (0.9, "synthetic_fixture") if is_synthetic else (None, "unavailable")
    if any(item.get("measured") is not True for item in inputs):
        return (None, "unavailable")
    quality = {"good": 1.0, "fresh": 1.0, "partial": 0.65, "unknown": 0.5, "stale": 0.0}
    factor = min((quality.get(str(item.get("quality", "unknown")).casefold(), 0.0) for item in inputs), default=0.0)
    if factor <= 0:
        return None, "unavailable"
    return round(factor, 3), "measured_inputs"
