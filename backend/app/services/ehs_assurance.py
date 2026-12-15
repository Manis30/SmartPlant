"""Validated EHS review inputs and deterministic advisory classification."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import case as sql_case, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import EhsAssuranceRecord, EhsIncident, WorkAction

_RANKS = {"low": 0, "medium": 1, "high": 2, "critical": 3}
RiskLevel = Literal["low", "medium", "high", "critical"]
LevelLabel = Annotated[str, Field(min_length=1, max_length=48)]


class RiskMatrix(BaseModel):
    model_config = ConfigDict(extra="forbid")

    likelihood_levels: list[LevelLabel] = Field(min_length=2, max_length=5)
    severity_levels: list[LevelLabel] = Field(min_length=2, max_length=5)
    cells: list[list[RiskLevel]] = Field(min_length=2, max_length=5)

    @model_validator(mode="after")
    def validate_cells(self):
        n_rows, n_cols = len(self.likelihood_levels), len(self.severity_levels)
        for labels in (self.likelihood_levels, self.severity_levels):
            normalized = {label.strip().casefold() for label in labels}
            if "" in normalized or len(normalized) != len(labels):
                raise ValueError("Risk matrix level labels must be nonblank and unique.")
        if len(self.cells) != n_rows or any(len(cells) != n_cols for cells in self.cells):
            raise ValueError("The risk matrix must include every likelihood and severity pair.")
        for i, cells in enumerate(self.cells):
            for j, value in enumerate(cells):
                if (i and _RANKS[self.cells[i - 1][j]] > _RANKS[value]) or (j and _RANKS[cells[j - 1]] > _RANKS[value]):
                    raise ValueError("The risk band must not decrease as likelihood or severity rises.")
        return self


class ReviewBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=120)
    observed_at_utc: AwareDatetime
    evidence_ids: list[Annotated[str, Field(min_length=1, max_length=24)]] = Field(min_length=1, max_length=12)
    notes: str = Field(min_length=3, max_length=1000)


class RiskAssessment(ReviewBase):
    kind: Literal["risk_assessment"]
    likelihood: int = Field(strict=True, ge=1, le=5)
    severity: int = Field(strict=True, ge=1, le=5)


class SiteInspection(ReviewBase):
    kind: Literal["inspection"]
    inspection_type: Literal["initial", "reinspection"]
    outcome: Literal["passed", "failed", "inconclusive"]


class IncidentInvestigation(ReviewBase):
    kind: Literal["investigation"]
    conclusion: Literal["cause_hypothesized", "cause_corroborated", "inconclusive"]


ReviewRequest = Annotated[RiskAssessment | SiteInspection | IncidentInvestigation, Field(discriminator="kind")]

_NEAR_MISS = re.compile(r"\b(?:near[ -]miss|close call|narrowly avoided)\b", re.IGNORECASE)
_HARM = re.compile(r"\b(?:injur(?:y|ies|ed)|fatal(?:ity)?|hospitali[sz]ed|burns?)\b", re.IGNORECASE)
_NEGATED_MISS = re.compile(r"\b(?:not|no|wasn't)\s+(?:an?\s+)?(?:near[ -]miss|close call)\b", re.IGNORECASE)
_NO_INJURY = re.compile(r"\bno\s+(?:reported\s+)?(?:injury|injuries)\b", re.IGNORECASE)


def classify_report(incident_type: str, description: str) -> Literal["possible_near_miss", "review_required"]:
    """Identify an explicit near-miss phrase without treating text as authority."""
    text = f"{incident_type[:120]} {description[:1000]}"
    if _NEAR_MISS.search(text) and not _HARM.search(_NO_INJURY.sub("", text)) and not _NEGATED_MISS.search(text):
        return "possible_near_miss"
    return "review_required"


def reinspection_allows_clearance(
    db: Session, *, incident: EhsIncident, action: WorkAction, work_evidence_id: str,
    now_utc: datetime, max_age_seconds: float,
) -> bool:
    if action.completed_at_utc is None:
        return False
    # Failed/inconclusive observations take precedence if observations share a timestamp.
    outcome = EhsAssuranceRecord.result["outcome"].as_string()
    row = db.scalar(select(EhsAssuranceRecord).where(
        EhsAssuranceRecord.plant_id == incident.plant_id, EhsAssuranceRecord.incident_id == incident.id,
        EhsAssuranceRecord.is_synthetic.is_(incident.is_synthetic),
        EhsAssuranceRecord.record_kind == "inspection",
        EhsAssuranceRecord.observed_at_utc >= action.completed_at_utc,
    ).order_by(EhsAssuranceRecord.observed_at_utc.desc(),
               sql_case((outcome == "passed", 1), else_=0),
               EhsAssuranceRecord.created_at_utc.desc(), EhsAssuranceRecord.id.desc()).limit(1))
    if row is None:
        return False
    age = (ensure_utc(now_utc) - ensure_utc(row.observed_at_utc)).total_seconds()
    return (
        0 <= age <= max_age_seconds and row.result.get("outcome") == "passed"
        and row.result.get("inspection_type") == "reinspection"
        and work_evidence_id in row.evidence_ids
    )
