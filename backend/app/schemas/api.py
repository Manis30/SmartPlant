from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ReplayStartRequest(BaseModel):
    scenario_key: str
    auto_complete: bool = False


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


class EnergyTriggerRequest(BaseModel):
    measure_type: Literal["standby_cut", "air_leak_repair", "tou_shift", "pf_correction"] = "tou_shift"
    line_id: str | None = "LN-C"
    asset_id: str | None = "AC-01"


class EhsReportRequest(BaseModel):
    zone_id: str = "Z01"
    incident_type: str = Field(default="Slip / Coolant Spill Hazard", max_length=120)
    severity: Literal["Low", "Medium", "High", "Critical"] = "High"
    description: str = Field(..., min_length=3, max_length=1000)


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
