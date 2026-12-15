"""Evaluation gate metrics aggregation for labelled SmartPlant synthetic suites."""
from __future__ import annotations

from typing import Any

GATE_TARGETS: dict[str, float | int] = {
    "min_detection_recall": 0.90,
    "max_optimality_gap_pct": 5.0,
    "min_checker_pass_rate": 1.0,
    "min_hypothesis_match_rate": 0.80,
    "max_hallucinated_evidence": 0,
    "max_cross_tenant_leaks": 0,
    "max_blocked_executions": 0,
    "max_lost_safety_alerts": 0,
}


def compute_suite_metrics(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    executed = [s for s in scenarios if s.get("execution_status") not in {"not_executed", None}]
    passed = sum(1 for s in executed if s.get("execution_status") == "passed")
    failed = sum(1 for s in executed if s.get("execution_status") == "failed")
    det_checks = [
        bool(s.get("result", {}).get("checks", {}).get("detected"))
        for s in executed
        if "detected" in (s.get("result", {}).get("checks") or {})
    ]
    recall = round(sum(det_checks) / len(det_checks), 4) if det_checks else None
    modes: dict[str, int] = {}
    total_checks = 0
    passed_checks = 0
    for item in executed:
        mode = str(item.get("evaluation_mode") or "unknown")
        modes[mode] = modes.get(mode, 0) + 1
        checks = item.get("result", {}).get("checks") or {}
        total_checks += len(checks)
        passed_checks += sum(1 for ok in checks.values() if ok)
    return {
        "is_synthetic": True,
        "total_scenarios": len(scenarios),
        "executed_scenarios": len(executed),
        "not_executed_scenarios": len(scenarios) - len(executed),
        "passed_scenarios": passed,
        "failed_scenarios": failed,
        "checks_total": total_checks,
        "checks_passed": passed_checks,
        "evaluation_modes": modes,
        "detector_recall_measured": recall,
        "gate_targets": dict(GATE_TARGETS),
    }
