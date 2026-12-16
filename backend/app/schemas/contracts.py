"""Shared typed manufacturing operational contracts (downtime, NCR, daily production, shift schedule)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DowntimeRecordContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    line_id: str
    asset_id: str | None = None
    started_at_utc: datetime | None = None
    ended_at_utc: datetime | None = None
    duration_minutes: float | None = None
    estimated_loss_units: float | None = None
    unit_name: str = "units"
    source_record_ids: list[str] = Field(default_factory=list)
    quality_flag: str = "unknown"
    is_synthetic: bool = True


class DailyProductionLineSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    line_id: str
    line_name: str
    status: str
    unit_name: str
    target_units: float
    actual_units: float | None = None
    variance_units: float | None = None
    good_units: float | None = None
    scrap_units: float | None = None
    downtime_minutes: float = 0.0
    measurement_basis: Literal["interval_counter", "estimated_rate", "unavailable_cumulative_only"] = "unavailable_cumulative_only"
    oee: dict[str, Any] | None = None
    rated_uph: float
    bottleneck: bool = False
    is_synthetic: bool = True


class DailyProductionReportContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plant_id: str
    report_date_local: str
    timezone: str
    measurement_window_start_utc: datetime | None = None
    measurement_window_end_utc: datetime | None = None
    lines: list[DailyProductionLineSummary]
    actual_units: float | None = None
    target_units: float
    variance_units: float | None = None
    actual_units_basis: str = "unavailable_cumulative_only"
    overlapping_downtime_merged_minutes: float = 0.0
    bottleneck_lines: list[str]
    downtime_records: list[DowntimeRecordContract]
    open_cases: list[dict[str, Any]]
    energy_intensity_kwh_per_unit: float | None = None
    summary_text: str
    is_synthetic: bool = True
    advisory_only: Literal[True] = True


class NonconformanceReportContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ncr_code: str
    plant_id: str
    case_id: str
    case_code: str
    line_id: str | None = None
    asset_id: str | None = None
    defect_or_deviation: str
    containment_action: str
    severity: Literal["Low", "Medium", "High", "Critical"]
    suspected_cause: str
    disposition: Literal["pending_review", "rework", "quarantine", "capa_required"]
    capa_action_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    requires_qualified_approval: Literal[True] = True
    is_synthetic: bool = True
    advisory_only: Literal[True] = True


class ShiftScheduleContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plant_id: str
    shift_id: str
    start_hour: int
    end_hour: int
    required_headcount: int
    assigned_count: int
    uncovered_count: int
    fatigue_violations: int = 0
    cert_expiries_within_14d: int = 0
    is_synthetic: bool = True
