from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator


class ReplayStartRequest(BaseModel):
    scenario_key: str
    auto_complete: bool = False


class LiveStreamRequest(BaseModel):
    active: bool


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "revise", "reject", "escalate"]
    comment: str = Field(default="", max_length=1000)
    approval_id: str | None = Field(default=None, max_length=36)


class ActionUpdateRequest(BaseModel):
    operation: Literal["start", "note", "complete", "fail"]
    note: str = Field(default="", max_length=1000)
    evidence_desc: str | None = Field(default=None, max_length=500)


class CommitmentUpdateRequest(BaseModel):
    operation: Literal["accept", "complete", "reschedule"]
    due_utc: datetime | None = None
    evidence: str | None = Field(default=None, min_length=3, max_length=1000)

    @field_validator("due_utc")
    @classmethod
    def _require_due_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
            raise ValueError("due_utc must include a timezone offset.")
        return value


class SourceEnvelope(BaseModel):
    source_id: str | None = Field(default=None, min_length=1, max_length=120)
    source_sequence: int | None = Field(default=None, ge=0)
    schema_version: int = Field(default=1, ge=1)
    source_ts_utc: datetime | None = None

    @field_validator("source_ts_utc")
    @classmethod
    def _require_source_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
            raise ValueError("source_ts_utc must include a timezone offset.")
        return value


class UtilityInjectRequest(SourceEnvelope):
    sensor_id: str = "S-AC-01-press"
    values: list[Annotated[float, Field(allow_inf_nan=False)] | None] = Field(
        default_factory=lambda: [4.65, 4.60, 4.55], min_length=1, max_length=300,  # type: ignore[arg-type]
    )
    quality_flag: Literal["good", "stale", "missing", "out_of_range", "comms_loss"] = "good"
    age_offset_s: int = Field(default=0, ge=0, le=86400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=160)


class WorkforceAbsenceRequest(SourceEnvelope):
    employee_id: str
    reason: str = Field(default="Unplanned sick leave (synthetic)", max_length=300)
    idempotency_key: str | None = None
    event_ts_utc: datetime | None = None
    source_system: str = Field(default="api_absence_event", min_length=1, max_length=48)
    planned: bool = False
    category: str | None = Field(default=None, max_length=48)


class WorkforceChangeEventRequest(SourceEnvelope):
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


class EnergyTriggerRequest(SourceEnvelope):
    measure_type: Literal["standby_cut", "air_leak_repair", "tou_shift", "pf_correction"] = "tou_shift"
    line_id: str | None = "LN-C"
    asset_id: str | None = "AC-01"
    idempotency_key: str | None = None


class ProductionContextEventRequest(SourceEnvelope):
    source_id: str = Field(..., min_length=1, max_length=120)
    source_ts_utc: datetime
    idempotency_key: str = Field(..., min_length=1, max_length=160)
    line_id: str = Field(..., min_length=1, max_length=32)
    status: Literal["running", "degraded", "stopped"] | None = None
    units_per_hour_actual: float | None = Field(default=None, ge=0, le=1_000_000)
    output_factor: float | None = Field(default=None, ge=0, le=2)
    status_reason: str | None = Field(default=None, max_length=500)
    order_code: str | None = Field(default=None, min_length=1, max_length=64)
    completed_qty: int | None = Field(default=None, ge=0, le=2_000_000_000)
    order_urgency_tier: Literal["Critical", "High", "Standard"] | None = None
    good_units_total: int | None = Field(default=None, ge=0, le=2_000_000_000)
    scrap_units_total: int | None = Field(default=None, ge=0, le=2_000_000_000)
    planned_stop: bool | None = None
    stop_reason_code: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _require_update(self) -> "ProductionContextEventRequest":
        if all(
            value is None
            for value in (
                self.status,
                self.units_per_hour_actual,
                self.output_factor,
                self.status_reason,
                self.completed_qty,
                self.order_urgency_tier,
                self.good_units_total,
                self.scrap_units_total,
                self.planned_stop,
                self.stop_reason_code,
            )
        ):
            raise ValueError("At least one production line or order field must be provided.")
        if (self.completed_qty is not None or self.order_urgency_tier is not None) and not self.order_code:
            raise ValueError("order_code is required when updating order progress or urgency.")
        return self


class ManualIssueReportRequest(BaseModel):
    location: str = Field(..., min_length=1, max_length=120)
    description: str = Field(..., min_length=3, max_length=2000)
    severity: Literal["Low", "Medium", "High", "Critical"] = "Medium"
    line_id: str | None = Field(default=None, max_length=32)
    asset_id: str | None = Field(default=None, max_length=32)


class ManualProductionObservationRequest(BaseModel):
    case_id: str = Field(..., min_length=1, max_length=36)
    line_id: str = Field(..., min_length=1, max_length=32)
    observed_at_utc: datetime
    status: Literal["running", "degraded", "stopped"]
    good_units_total: int | None = Field(default=None, ge=0)
    scrap_units_total: int | None = Field(default=None, ge=0)
    confirmer_issuer: str = Field(..., min_length=1, max_length=255)
    confirmer_subject: str = Field(..., min_length=1, max_length=255)


class EhsReportRequest(SourceEnvelope):
    zone_id: str = "Z01"
    incident_type: str = Field(default="Slip / Coolant Spill Hazard", max_length=120)
    severity: Literal["Low", "Medium", "High", "Critical"] = "High"
    description: str = Field(..., min_length=3, max_length=1000)
    idempotency_key: str | None = None


class EhsClearanceRequest(BaseModel):
    capa_reference: str = Field(..., min_length=3, max_length=200, description="Must match the completion evidence recorded on the completed EHS action commitment.")
    reinspection_reference: str = Field(..., min_length=3, max_length=200, description="EVD evidence code for good-quality WORK_LOG evidence attached to the completed EHS action.")
    permit_reference: str | None = Field(default=None, min_length=2, max_length=200, description="Optional site permit_id; when supplied it must be correlated, current, and closed or cancelled.")
    notes: str = Field(default="", max_length=1000)


class EhsPanelEventRequest(SourceEnvelope):
    source_id: str = Field(..., min_length=1, max_length=120)
    source_ts_utc: datetime
    idempotency_key: str = Field(..., min_length=1, max_length=160)
    panel_id: str = Field(..., min_length=1, max_length=64)
    zone_id: str = Field(..., min_length=1, max_length=32)
    signal_kind: Literal["alarm", "fault", "supervisory"]
    message: str = Field(default="Read-only fire panel event", min_length=3, max_length=300)

    @field_validator("source_ts_utc")
    @classmethod
    def _require_panel_timestamp_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("source_ts_utc must include an explicit timezone offset.")
        return value


class EhsPanelHeartbeatRequest(SourceEnvelope):
    source_id: str = Field(..., min_length=1, max_length=120)
    source_ts_utc: datetime
    idempotency_key: str = Field(..., min_length=1, max_length=160)
    panel_id: str = Field(..., min_length=1, max_length=64)
    zone_id: str = Field(..., min_length=1, max_length=32)
    reported_state: Literal["connected", "communication_fault"]

    @field_validator("source_ts_utc")
    @classmethod
    def _require_heartbeat_timestamp_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("source_ts_utc must include an explicit timezone offset.")
        return value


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


class CustomerAgreedBaselineRequest(BaseModel):
    baseline_sec: float = Field(gt=0, le=3600)
    target_sec: float = Field(gt=0, le=3600)
    evidence_reference: str = Field(min_length=3, max_length=512)
    effective_from_utc: datetime

    @field_validator("evidence_reference")
    @classmethod
    def _require_evidence_reference(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("evidence_reference must identify a customer-approved source.")
        return cleaned

    @field_validator("effective_from_utc")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("effective_from_utc must include a timezone offset.")
        return value


class PlantActionPolicyUpdateRequest(BaseModel):
    tier: int = Field(ge=0, le=4)
    approver_roles: list[str] = Field(default_factory=list, max_length=8)
    executor_roles: list[str] | None = Field(default=None, max_length=8)
    undo_window_seconds: int = Field(default=0, ge=0, le=86400)
    change_reason: str = Field(..., min_length=5, max_length=500)


class ConnectorTagMappingRequest(BaseModel):
    sensor_id: str = Field(..., min_length=1, max_length=64)
    node_id: str = Field(..., min_length=3, max_length=256)

    @field_validator("node_id")
    @classmethod
    def _validate_node_id(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith(("i=", "s=", "g=", "b=", "ns=")):
            raise ValueError("node_id must be an OPC UA NodeId such as 'ns=2;s=Compressor.Pressure'.")
        return value


class OpcUaConnectorUpdateRequest(BaseModel):
    name: str = Field(default="OT Historian", min_length=2, max_length=80)
    enabled: bool = True
    endpoint_url: str = Field(..., min_length=12, max_length=512)
    poll_interval_seconds: int = Field(default=5, ge=2, le=300)
    timeout_seconds: int = Field(default=5, ge=1, le=30)
    security_policy: Literal["Basic256Sha256", "Aes128_Sha256_RsaOaep", "Aes256_Sha256_RsaPss"] = "Basic256Sha256"
    security_mode: Literal["Sign", "SignAndEncrypt"] = "SignAndEncrypt"
    username_env_var: str | None = Field(default=None, pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    password_env_var: str | None = Field(default=None, pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    client_certificate_env_var: str | None = Field(default=None, pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    private_key_env_var: str | None = Field(default=None, pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    server_certificate_env_var: str | None = Field(default=None, pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    tag_mappings: list[ConnectorTagMappingRequest] = Field(default_factory=list, max_length=500)
    change_reason: str = Field(..., min_length=5, max_length=500)

    @field_validator("endpoint_url")
    @classmethod
    def _validate_endpoint(cls, value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)
        if parsed.scheme != "opc.tcp" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("endpoint_url must be an opc.tcp://host:port URL without embedded credentials, query, or fragment.")
        return value

    @field_validator("tag_mappings")
    @classmethod
    def _validate_unique_tag_mappings(cls, values: list[ConnectorTagMappingRequest]) -> list[ConnectorTagMappingRequest]:
        sensors = [row.sensor_id for row in values]
        if len(sensors) != len(set(sensors)):
            raise ValueError("Each sensor_id may appear only once in tag_mappings.")
        return values

    @model_validator(mode="after")
    def _validate_credential_references(self) -> "OpcUaConnectorUpdateRequest":
        if bool(self.username_env_var) != bool(self.password_env_var):
            raise ValueError("Username and password environment variable references must be configured together.")
        cert_refs = [self.client_certificate_env_var, self.private_key_env_var, self.server_certificate_env_var]
        if any(cert_refs) and not all(cert_refs):
            raise ValueError("Client certificate, private key, and server certificate references must be configured together.")
        if self.enabled and not all(cert_refs):
            raise ValueError("Enabled OPC UA connectors require client certificate, private key, and server certificate references.")
        if self.enabled and not self.tag_mappings:
            raise ValueError("At least one tag mapping is required before enabling an OPC UA connector.")
        return self


class TeamsNotificationRouteUpdateRequest(BaseModel):
    enabled: bool = True
    webhook_env_var: str = Field(..., pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    change_reason: str = Field(..., min_length=5, max_length=500)


class CmmsRouteUpdateRequest(BaseModel):
    endpoint_url: str = Field(..., min_length=12, max_length=512)
    bearer_token_env_var: str = Field(..., pattern=r"^SMARTPLANT_[A-Z0-9_]+$", max_length=96)
    enabled: bool = True
    change_reason: str = Field(..., min_length=5, max_length=500)


class CmmsResubmissionRequest(BaseModel):
    reason: str = Field(..., min_length=5, max_length=500)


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
    confidence: float | None = Field(ge=0.0, le=1.0)
    expected_benefit: str = Field(..., min_length=3, max_length=500)
    risks_constraints: str = Field(..., min_length=3, max_length=500)
    owner_role: str = Field(..., min_length=2, max_length=80)
    owner_name: str = Field(..., min_length=2, max_length=120)
    deadline_utc: str = Field(..., min_length=10, max_length=64)
    approval_required: bool
    restricted_action_type: str | None = None
    allowed_auto_action: bool = False
