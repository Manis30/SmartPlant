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
