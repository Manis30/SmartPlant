from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ReplayStartRequest(BaseModel):
    scenario_key: str
    auto_complete: bool = False


class LiveStreamRequest(BaseModel):
    active: bool


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "revise", "reject", "escalate"]
    comment: str = Field(default="", max_length=1000)


class ActionUpdateRequest(BaseModel):
    operation: Literal["start", "note", "complete", "fail"]
    note: str = Field(default="", max_length=1000)
    evidence_desc: str | None = Field(default=None, max_length=500)


class UtilityInjectRequest(BaseModel):
    sensor_id: str = "S-AC-01-press"
    values: list[float | None] = Field(default_factory=lambda: [4.65, 4.60, 4.55])
    quality_flag: Literal["good", "stale", "missing", "out_of_range", "comms_loss"] = "good"
    age_offset_s: int = 0
    idempotency_key: str | None = None


class WorkforceAbsenceRequest(BaseModel):
    employee_id: str
    reason: str = Field(default="Unplanned sick leave (synthetic)", max_length=300)
    idempotency_key: str | None = None
    event_ts_utc: datetime | None = None
    source_system: str = Field(default="api_absence_event", min_length=1, max_length=48)
    planned: bool = False
    category: str | None = Field(default=None, max_length=48)


class WorkforceChangeEventRequest(BaseModel):
    event_type: Literal[
        "absence",
        "separation",
        "vendor_capacity_change",
        "return_from_absence",
        "vendor_recovery",
    ]
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    source_system: str = Field(..., min_length=1, max_length=48)
    event_ts_utc: datetime
    employee_id: str | None = None
    vendor_id: str | None = None
    reason: str = Field(default="Workforce operational change (synthetic)", max_length=300)
    category: str | None = Field(default=None, max_length=48)
    planned: bool = False
    voluntary: bool = True
    new_contract_headcount_cap: int | None = Field(default=None, ge=0, le=500)
    new_active_status: bool | None = None
    is_correction: bool = False
    supersedes_idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("event_ts_utc")
    @classmethod
    def _require_tz_aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.tzinfo.utcoffset(v) is None:
            raise ValueError("event_ts_utc must include an explicit timezone offset (e.g. 'Z' or '+05:30').")
        return v


class EnergyTriggerRequest(BaseModel):
    measure_type: Literal["standby_cut", "air_leak_repair", "tou_shift", "pf_correction"] = "tou_shift"
    line_id: str | None = "LN-C"
    asset_id: str | None = "AC-01"
    idempotency_key: str | None = None


class EhsReportRequest(BaseModel):
    zone_id: str = "Z01"
    incident_type: str = Field(default="Slip / Coolant Spill Hazard", max_length=120)
    severity: Literal["Low", "Medium", "High", "Critical"] = "High"
    description: str = Field(..., min_length=3, max_length=1000)
    idempotency_key: str | None = None


class ThresholdUpdateRequest(BaseModel):
    key: str
    value_num: float | None = None
    value_text: str | None = None


class PriorityWeightsRequest(BaseModel):
    safety: float = Field(ge=0.0, le=1.0)
    production_impact: float = Field(ge=0.0, le=1.0)
    order_urgency: float = Field(ge=0.0, le=1.0)
    downtime: float = Field(ge=0.0, le=1.0)
    cost: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)


class MeterBoundaryUpdateRequest(BaseModel):
    supports_idle_calc: bool
    supports_mv: bool


class CopilotChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    case_id: str | None = None
    session_id: str | None = None


class ValidatedRecommendation(BaseModel):
    """Structured agent recommendation validated before database persistence."""

    id: str = Field(..., min_length=3, max_length=64)
    domain: Literal["utilities", "energy", "workforce", "ehs"]
    title: str = Field(..., min_length=3, max_length=240)
    reason: str = Field(..., min_length=3, max_length=1000)
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    expected_benefit: str = Field(..., min_length=3, max_length=500)
    risks_constraints: str = Field(..., min_length=3, max_length=500)
    owner_role: str = Field(..., min_length=2, max_length=80)
    owner_name: str = Field(..., min_length=2, max_length=120)
    deadline_utc: str = Field(..., min_length=10, max_length=64)
    approval_required: bool
    restricted_action_type: str | None = None
    allowed_auto_action: bool = False
