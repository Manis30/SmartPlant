from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.services.ehs_assurance import RiskMatrix, classify_report, reinspection_allows_clearance

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_risk_matrix_requires_complete_nondecreasing_rows():
    levels = {"likelihood_levels": ["unlikely", "likely"], "severity_levels": ["minor", "major"]}
    matrix = RiskMatrix(**levels, cells=[["low", "medium"], ["high", "critical"]])
    assert matrix.cells[1][0] == "high"
    with pytest.raises(ValidationError):
        RiskMatrix(**levels, cells=[["low", "high"], ["medium", "medium"]])
    with pytest.raises(ValidationError):
        RiskMatrix(**levels, cells=[["low"], ["high"]])


def test_near_miss_label_is_conservative():
    assert classify_report("Near miss", "No injuries were reported.") == "possible_near_miss"
    assert classify_report("Near miss", "An operator was injured.") == "review_required"
    assert classify_report("Observation", "This was not a near miss.") == "review_required"


def test_reinspection_requires_current_pass_and_matching_work_log():
    inc = SimpleNamespace(id="incident", plant_id="plant", is_synthetic=False)
    action = SimpleNamespace(completed_at_utc=NOW - timedelta(minutes=30))
    review = SimpleNamespace(
        observed_at_utc=NOW - timedelta(minutes=1), evidence_ids=["EVD-1"],
        result={"outcome": "passed", "inspection_type": "reinspection"},
    )
    db = SimpleNamespace(scalar=lambda _: review)
    kwargs = {"incident": inc, "action": action, "now_utc": NOW, "max_age_seconds": 300}
    assert reinspection_allows_clearance(db, work_evidence_id="EVD-1", **kwargs)
    assert not reinspection_allows_clearance(db, work_evidence_id="EVD-2", **kwargs)
    review.result["outcome"] = "failed"
    assert not reinspection_allows_clearance(db, work_evidence_id="EVD-1", **kwargs)
    review.result["outcome"] = "passed"
    review.observed_at_utc = NOW - timedelta(minutes=6)
    assert not reinspection_allows_clearance(db, work_evidence_id="EVD-1", **kwargs)
