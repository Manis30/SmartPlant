from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol


class HistorianTelemetryAdapter(Protocol):
    """Read-only OT historian / OPC UA / Modbus adapter contract. Never writes to PLC/SCADA."""

    def fetch_latest_readings(self, plant_id: str, sensor_ids: list[str]) -> list[dict[str, Any]]:
        ...


class MesProductionAdapter(Protocol):
    """Read-only MES / PLC counter adapter for line status, throughput, and order urgency."""

    def get_line_production_context(self, plant_id: str, line_ids: list[str], at_utc: datetime) -> dict[str, Any]:
        ...


class CmmsWorkOrderAdapter(Protocol):
    """CMMS work-order draft & maintenance history adapter (creates draft/advisory requests per policy)."""

    def list_asset_history(self, plant_id: str, asset_id: str) -> list[dict[str, Any]]:
        ...

    def prepare_work_request(self, plant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ...


class WorkforceRosterAdapter(Protocol):
    """Read-only HRMS / biometric attendance & VMS intake contract for roster, absences, separations, and vendor capacity. Never writes to HRMS/VMS."""

    def get_shift_roster(self, plant_id: str, shift_id: str) -> list[dict[str, Any]]:
        ...

    def ingest_workforce_change_event(self, plant_id: str, event: dict[str, Any]) -> dict[str, Any]:
        ...


class EhsIncidentAdapter(Protocol):
    """Human EHS intake + read-only fire-panel events and connectivity heartbeats."""

    def submit_report(self, plant_id: str, report: dict[str, Any]) -> dict[str, Any]:
        ...

    def ingest_panel_event(self, plant_id: str, event: dict[str, Any]) -> dict[str, Any]:
        ...

    def ingest_panel_heartbeat(self, plant_id: str, heartbeat: dict[str, Any]) -> dict[str, Any]:
        ...


ADAPTER_CATALOG: list[dict[str, Any]] = [
    {
        "domain": "Utilities / OT Telemetry",
        "interface": "HistorianTelemetryAdapter",
        "active_implementation": "SyntheticHistorianAdapter plus optional OPC UA polling and bounded telemetry CSV import",
        "direction": "Read-only (OPC UA / Modbus TCP / Historian)",
        "customer_integration_required": "OT DMZ gateway, read-only service account, tag_map address mapping, quality-code mapping; CSV is for bounded historian backfill, not a real-time substitute.",
        "example_payload": {
            "plant_id": "PL-01",
            "sensor_id": "S-AC-01-press",
            "source_address": "ns=2;s=AC-01.press",
            "ts_utc": "2026-12-09T04:15:02Z",
            "value": 4.55,
            "unit": "bar",
            "quality_flag": "good",
        },
    },
    {
        "domain": "Production / MES",
        "interface": "MesProductionAdapter",
        "active_implementation": "SyntheticMesAdapter plus authenticated timestamped /api/v1/events/production intake",
        "direction": "Inbound, read-only with respect to MES; ingested state can trigger SmartPlant verification",
        "customer_integration_required": "MES webhook or incremental feed with stable event key, sequence, source timestamp, line status, good-unit rate, and order progress.",
        "example_payload": {
            "source_id": "mes-line-events",
            "source_sequence": 7812,
            "schema_version": 1,
            "source_ts_utc": "2026-12-10T04:15:02Z",
            "idempotency_key": "mes-line-events:7812",
            "line_id": "LN-A",
            "status": "stopped",
            "units_per_hour_actual": 0.0,
            "order_code": "PO-AUTO-881",
            "order_urgency_tier": "Critical",
        },
    },
    {
        "domain": "Maintenance / CMMS",
        "interface": "CmmsWorkOrderAdapter",
        "active_implementation": "SyntheticCmmsAdapter plus explicit, at-most-once generic REST submission for approved action drafts",
        "direction": "Read history + prepare and explicitly submit action-bound-approved work request drafts",
        "customer_integration_required": "SAP PM / Maximo / Fiix REST API credentials, field/status mapping, and customer-side work-order approval policy.",
        "example_payload": {
            "plant_id": "PL-01",
            "asset_id": "AC-01",
            "work_request_code": "ACT-1001",
            "requires_approval": True,
            "restricted_action_type": "equipment_isolation",
        },
    },
    {
        "domain": "Workforce / HRMS & Vendor VMS",
        "interface": "WorkforceRosterAdapter",
        "active_implementation": "SyntheticWorkforceAdapter plus OIDC-protected roster/vendor CSV imports and idempotent workforce change events",
        "direction": "Read-only / Inbound event intake (HRMS & Vendor VMS); zero outbound HR/vendor writes",
        "customer_integration_required": "Customer-specific HRMS/VMS field mapping, scheduled API or secure file transport, labor OT/rest sign-off, and privacy notice. CSV onboarding is a bounded import, not a streaming connector.",
        "example_payload": {
            "plant_id": "PL-01",
            "shift_id": "SH-A",
            "employee_id": "E041",
            "eligible": True,
            "constraints_checked": ["skill", "valid_loto_cert", "rest_hours>=11", "ot<=20h"],
        },
    },
    {
        "domain": "EHS / Safety",
        "interface": "EhsIncidentAdapter",
        "active_implementation": "SyntheticEhsAdapter + human incident reports + OIDC-authenticated durable panel event intake and connectivity-only heartbeat intake",
        "direction": "Human report intake + read-only panel events and heartbeats (never clears or overrides statutory alarms)",
        "customer_integration_required": "Customer panel gateway, commissioned panel inventory, and zone/event mapping; a connected heartbeat proves connectivity only, not zone safety or hazard clearance. EHS closure still requires a human CAPA action.",
        "example_payload": {
            "plant_id": "PL-01",
            "zone_id": "Z01",
            "incident_type": "Coolant Spill",
            "severity": "High",
            "live_cctv_claimed": False,
        },
        "heartbeat_example": {
            "panel_id": "FACP-01",
            "zone_id": "Z01",
            "reported_state": "connected",
            "source_id": "fire-panel-gateway",
            "source_ts_utc": "2026-12-10T04:15:02Z",
            "idempotency_key": "fire-panel-gateway:heartbeat:7812",
            "source_sequence": 7812,
            "safety_clearance_asserted": False,
        },
    },
]


SOURCE_INTEGRATION_MAPPINGS: list[dict[str, Any]] = [
    {
        "source_key": "opcua_historian_telemetry",
        "name": "OPC UA & Historian Telemetry",
        "direction": "read_only_inbound",
        "required_fields": ["plant_id", "sensor_id", "source_address", "source_ts_utc", "value", "unit", "quality_flag", "idempotency_key"],
        "external_identifiers": ["source_address", "source_id", "node_id"],
        "internal_identifiers": ["plant_id", "sensor_id", "asset_id", "line_id", "zone_id", "connector_id"],
        "units": "Per TagMapping.unit (e.g., bar, mm/s, C, kW, A)",
        "timezone": "UTC on wire (source_ts_utc required tz-aware ISO-8601); mapped to Plant.timezone on display",
        "source_timestamp": "source_ts_utc",
        "ingestion_cadence": "5s–60s polling or edge push; bounded CSV backfill (/api/v1/integrations/imports/telemetry-csv)",
        "quality_flags": ["good", "stale", "missing", "out_of_range", "comms_loss"],
        "idempotency_rules": "Unique (plant_id, idempotency_key) in SourceEvent with payload digest verification",
        "authentication_requirements": "OIDC JWT + plant entitlement or plant-bound IntegrationServiceAccount bearer token; SignAndEncrypt for live OPC UA",
        "missing_data_behavior": "Marks capability degraded; never fabricates normal telemetry or clears equipment alarms on missing/stale data",
        "csv_fallback_endpoint": "/api/v1/integrations/imports/telemetry-csv",
    },
    {
        "source_key": "energy_meter_readings",
        "name": "Energy Meter Readings",
        "direction": "read_only_inbound",
        "required_fields": ["plant_id", "meter_code", "asset_id_or_line_id", "source_ts_utc", "kwh_or_kw", "power_factor", "quality_flag", "idempotency_key"],
        "external_identifiers": ["meter_code", "source_id", "source_address"],
        "internal_identifiers": ["plant_id", "meter_boundary_id", "asset_id", "line_id"],
        "units": "kWh, kW, kVA, ratio (power_factor 0..1), Plant.currency_code",
        "timezone": "UTC storage (source_ts_utc tz-aware); Plant.timezone for TOU tariff windows",
        "source_timestamp": "source_ts_utc",
        "ingestion_cadence": "15m utility interval or 60s submeter telemetry / /api/v1/events/energy",
        "quality_flags": ["good", "stale", "missing", "unsupported_boundary"],
        "idempotency_rules": "Unique (plant_id, idempotency_key); M&V evaluation deduplicates per window",
        "authentication_requirements": "OIDC JWT or single-domain IntegrationServiceAccount scoped to energy/plant",
        "missing_data_behavior": "Energy M&V stays Pending or Rejected; never promotes modelled estimates to verified savings",
        "csv_fallback_endpoint": "/api/v1/integrations/imports/telemetry-csv",
    },
    {
        "source_key": "mes_production_observations",
        "name": "MES Production Observations",
        "direction": "read_only_inbound",
        "required_fields": ["plant_id", "source_id", "source_ts_utc", "idempotency_key", "line_id", "status"],
        "external_identifiers": ["source_id", "source_sequence", "order_code"],
        "internal_identifiers": ["plant_id", "line_id", "source_event_id", "order_id"],
        "units": "ProductionLine.unit_name, units/hour, integer good_units_total & scrap_units_total counters",
        "timezone": "UTC timestamps mapped strictly to Plant.timezone shift & day boundaries",
        "source_timestamp": "source_ts_utc",
        "ingestion_cadence": "Event-driven webhook (/api/v1/events/production) or bounded CSV import (/api/v1/integrations/imports/production-csv)",
        "quality_flags": ["good", "suspect", "bad", "stale"],
        "idempotency_rules": "Unique (plant_id, source_event_id) on LineStateTransition + composite deduplication on duplicate transitions",
        "authentication_requirements": "OIDC JWT + Plant Manager/Supervisor role or scoped MES service token",
        "missing_data_behavior": "Sets actual_units=None and OEE=None when opening/closing counters or quality counts are absent; never guesses from cumulative orders",
        "csv_fallback_endpoint": "/api/v1/integrations/imports/production-csv",
    },
    {
        "source_key": "cmms_maintenance_records",
        "name": "CMMS Maintenance Records & Work Request Drafts",
        "direction": "read_history_plus_approved_draft_export",
        "required_fields": ["plant_id", "asset_id", "work_request_code", "fault_type_or_title", "status", "source_ts_utc"],
        "external_identifiers": ["external_wo_id", "external_status"],
        "internal_identifiers": ["plant_id", "asset_id", "line_id", "action_id", "case_id"],
        "units": "downtime_min (minutes), cost (Plant.currency_code)",
        "timezone": "UTC timestamps displayed in Plant.timezone",
        "source_timestamp": "source_ts_utc / completed_at_utc",
        "ingestion_cadence": "On-demand history query + explicit at-most-once worker export only after ExecutionAuthorization passes",
        "quality_flags": ["verified", "draft", "stale", "missing"],
        "idempotency_rules": "Action-bound ExecutionAuthorization.idempotency_key + snapshot-bound PlanHash",
        "authentication_requirements": "Customer CMMS host allow-list + per-plant secret token; restricted work requires persisted human ApprovalRecord",
        "missing_data_behavior": "Treats missing asset history as investigation limitation; blocks live isolation without valid permits and approvals",
        "csv_fallback_endpoint": None,
    },
    {
        "source_key": "hrms_attendance_roster",
        "name": "HRMS Attendance & Roster Records",
        "direction": "read_only_inbound",
        "required_fields": ["plant_id", "employee_id", "shift_id", "skill_codes", "source_system", "event_ts_utc", "idempotency_key"],
        "external_identifiers": ["employee_code", "external_hr_id", "source_system"],
        "internal_identifiers": ["plant_id", "employee_id", "shift_id", "line_id", "skill_definition_id"],
        "units": "hours (rest_hours, weekly_overtime_hours), minutes (assignable_minutes)",
        "timezone": "UTC event_ts_utc + Plant.timezone shift schedule boundaries",
        "source_timestamp": "event_ts_utc / snapshot_observed_at_utc",
        "ingestion_cadence": "Event webhook (/api/v1/workforce/events) or bounded CSV import (/api/v1/integrations/imports/workforce-roster-csv)",
        "quality_flags": ["fresh", "stale", "out_of_order_stale_rejected"],
        "idempotency_rules": "Key + payload hash check (409 conflict on payload mismatch); older timestamps preserve history without overwriting newer state",
        "authentication_requirements": "OIDC JWT + Workforce Coordinator/Plant Manager role; never stores unnecessary PII; excludes demographics from operational routing",
        "missing_data_behavior": "Marks staffing eligibility unverified / blocks auto-assignment; never writes back to customer HRMS",
        "csv_fallback_endpoint": "/api/v1/integrations/imports/workforce-roster-csv",
    },
    {
        "source_key": "vendor_workforce_capacity",
        "name": "Vendor Workforce Capacity",
        "direction": "read_only_inbound",
        "required_fields": ["plant_id", "vendor_id", "active", "contract_headcount_cap", "source_system", "event_ts_utc", "idempotency_key"],
        "external_identifiers": ["vendor_code", "vms_contract_id"],
        "internal_identifiers": ["plant_id", "vendor_id"],
        "units": "headcount (integer cap), cost (Plant.currency_code / hour)",
        "timezone": "UTC timestamps localized to Plant.timezone",
        "source_timestamp": "event_ts_utc",
        "ingestion_cadence": "VMS event (/api/v1/workforce/events) or bounded CSV (/api/v1/integrations/imports/workforce-vendors-csv)",
        "quality_flags": ["fresh", "stale", "missing"],
        "idempotency_rules": "Payload hash + timestamp monotonicity against latest accepted vendor change",
        "authentication_requirements": "OIDC JWT + Workforce Coordinator/Plant Manager role; vendor dispatch remains approval-gated and read-only toward external VMS",
        "missing_data_behavior": "Excludes unverified vendor capacity from CP-SAT cover plans cleanly",
        "csv_fallback_endpoint": "/api/v1/integrations/imports/workforce-vendors-csv",
    },
    {
        "source_key": "ehs_permits_and_incidents",
        "name": "EHS Permits, LOTO Observations & Fire-Panel / Incident Records",
        "direction": "human_intake_plus_read_only_panel_feed",
        "required_fields": ["plant_id", "zone_id", "permit_id_or_ehs_code", "status", "source_ts_utc", "idempotency_key"],
        "external_identifiers": ["permit_id", "panel_id", "source_reference"],
        "internal_identifiers": ["plant_id", "zone_id", "line_id", "asset_id", "case_id", "service_account_id"],
        "units": "timestamps (UTC) + categorical states (active, suspended, closed, verified_applied)",
        "timezone": "UTC storage localized to Plant.timezone",
        "source_timestamp": "source_updated_at_utc / loto_observed_at_utc / source_ts_utc",
        "ingestion_cadence": "Durable webhook intake (/api/v1/ehs/events, /api/v1/ehs/permits, /api/v1/ehs/incidents)",
        "quality_flags": ["current", "expired", "stale_over_300s", "loto_unverified"],
        "idempotency_rules": "Unique (plant_id, idempotency_key); panel heartbeats track source_sequence without clearing hazards",
        "authentication_requirements": "Scoped IntegrationServiceAccount or authorized EHS operator; general supervisor role cannot clear hazards automatically",
        "missing_data_behavior": "Safety Critic blocks physical work (`permit_missing_stale_or_expired` / `loto_unverified`); never auto-renews permits",
        "csv_fallback_endpoint": None,
    },
    {
        "source_key": "sops_and_equipment_manuals",
        "name": "SOPs & Equipment Manuals (RAG Knowledge Corpus)",
        "direction": "reviewed_document_ingestion",
        "required_fields": ["plant_id", "document_code", "domain", "title", "doc_type", "effective_from_utc", "content_or_text_pdf"],
        "external_identifiers": ["source_reference", "document_code"],
        "internal_identifiers": ["plant_id", "document_id", "chunk_id", "asset_ids"],
        "units": "page_or_section (e.g., page:1, section:...), chunk_index, embedding dimensions",
        "timezone": "UTC effective_from_utc / effective_to_utc",
        "source_timestamp": "effective_from_utc",
        "ingestion_cadence": "On-demand reviewed document ingestion (/api/v1/knowledge/documents)",
        "quality_flags": ["reviewed", "superseded", "pdf_encrypted_unsupported", "pdf_scanned_or_empty_unsupported"],
        "idempotency_rules": "Versioned by (plant_id, document_code, version); uploading newer active version marks prior version inactive",
        "authentication_requirements": "OIDC JWT + Plant Manager role; retrieved chunks tagged untrusted_data=True",
        "missing_data_behavior": "Rejects scanned/encrypted PDFs cleanly via PdfExtractionError; degrades explicitly on missing pgvector or unavailable embeddings",
        "csv_fallback_endpoint": "/api/v1/knowledge/documents",
    },
]
