"""Allow-list the structured facts eligible for advisory model requests."""
from __future__ import annotations

import math
import re
from typing import Any

_CONTAINERS = frozenset({"action_plan", "prerequisites", "evidence_ids", "known_evidence_ids",
                         "candidate_missing_evidence_categories", "domains_involved", "focus_case",
                         "unresolved_cases", "pending_mv", "open_ehs"})
_NUMBERS = frozenset({"open_case_count", "readiness_score", "output_loss_uph",
                      "priority_score", "est_kwh", "est_cost"})
_FLAGS = frozenset({"is_synthetic", "requires_approval", "equipment_recovered", "production_recovered"})
_CODES = {
    "case_code": re.compile(r"(?:CS|CASE|C)-[0-9]{1,16}"),
    "action_code": re.compile(r"(?:ACT|WA)-[0-9]{1,16}"),
    "evidence_ids": re.compile(r"(?:EV|EVD)-[0-9]{1,16}"),
    "mv_code": re.compile(r"MV-[0-9]{1,16}"),
    "ehs_code": re.compile(r"EHS-[0-9]{1,16}"),
}
_LABELS = {
    "domain": frozenset({"utilities", "energy", "workforce", "ehs"}),
    "status": frozenset({
        "Detected", "Case Opened", "Pending Approval", "Approved", "Assigned", "In Progress",
        "In Execution", "Pending Verification", "Verification Failed", "Verifying",
        "Escalated", "Closed", "Pending", "Rejected", "Verified", "Measured_NoSavings",
        "Completed", "Failed", "Superseded",
    }),
    "candidate_missing_evidence_categories": frozenset({
        "equipment_state", "permit_loto", "work_completion", "energy_baseline",
        "production_state", "staffing_coverage", "ehs_clearance",
    }),
}
_ALIASES = {
    "primary_domain": "domain", "domains_involved": "domain", "case_status": "status",
    "known_evidence_ids": "evidence_ids",
}


def project_advisory_context(context: dict[str, Any]) -> dict[str, Any]:
    """Drop unknown keys and free text, including in nested lists and objects."""
    def project(key: str, value: Any, depth: int) -> Any:
        if depth > 6:
            return None
        if key in _CONTAINERS:
            if isinstance(value, dict):
                return fields(value, depth + 1)
            if isinstance(value, list):
                result = []
                for item in value[:60]:
                    safe = fields(item, depth + 1) if isinstance(item, dict) else scalar(key, item)
                    if safe is not None and safe != {}:
                        result.append(safe)
                return result
        return scalar(key, value)

    def scalar(key: str, value: Any) -> Any:
        if key in _NUMBERS and (
            (type(value) is int and abs(value) <= 10**18) or (type(value) is float and math.isfinite(value))
        ):
            return value
        if key in _FLAGS and type(value) is bool:
            return value
        if isinstance(value, str) and len(value) <= 64:
            canonical = _ALIASES.get(key, key)
            pattern = _CODES.get(canonical)
            if value in _LABELS.get(canonical, ()) or (pattern and pattern.fullmatch(value)):
                return value
        return None

    def fields(values: dict[str, Any], depth: int) -> dict[str, Any]:
        result = {}
        for key, value in values.items():
            safe = project(key, value, depth)
            if safe is not None:
                result[key] = safe
        return result

    return fields(context, 0)
