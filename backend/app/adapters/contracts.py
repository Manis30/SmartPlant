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
    """Human-reported EHS intake + read-only certified fire/emergency panel status adapter."""

    def submit_report(self, plant_id: str, report: dict[str, Any]) -> dict[str, Any]:
        ...


ADAPTER_CATALOG: list[dict[str, Any]] = [
    {
        "domain": "Utilities / OT Telemetry",
        "interface": "HistorianTelemetryAdapter",
        "active_implementation": "SyntheticHistorianAdapter (PostgreSQL telemetry_readings)",
        "direction": "Read-only (OPC UA / Modbus TCP / Historian)",
        "customer_integration_required": "OT DMZ gateway, read-only service account, tag_map address mapping, quality-code mapping.",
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
        "active_implementation": "SyntheticMesAdapter (PostgreSQL production_lines & production_orders)",
        "direction": "Read-only (MES REST API / PLC production counters)",
        "customer_integration_required": "MES order priority feed, good-unit counters aligned to [t_start, t_end) buckets.",
        "example_payload": {
            "plant_id": "PL-01",
            "line_id": "LN-A",
            "status": "stopped",
            "units_per_hour_actual": 0.0,
            "order_code": "PO-AUTO-881",
            "urgency_tier": "Critical",
        },
    },
    {
        "domain": "Maintenance / CMMS",
        "interface": "CmmsWorkOrderAdapter",
        "active_implementation": "SyntheticCmmsAdapter (PostgreSQL work_actions & maintenance_history_seed)",
        "direction": "Read history + policy-gated draft work request submission",
        "customer_integration_required": "SAP PM / Maximo / Fiix REST API credentials and work-order approval policy mapping.",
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
        "active_implementation": "SyntheticWorkforceAdapter (PostgreSQL employees, vendors, absences, attritions)",
        "direction": "Read-only / Inbound event intake (HRMS & Vendor VMS); zero outbound HR/vendor writes",
        "customer_integration_required": "HRMS webhook/read view (absences, separations), VMS contractor cap/SLA feed, labor OT/rest sign-off, DPDP privacy notice.",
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
        "active_implementation": "SyntheticEhsAdapter (Human-reported incidents + SOP-EHS-01 reference)",
        "direction": "Human report intake + read-only certified fire panel dry-contact",
        "customer_integration_required": "EHS portal/form integration and read-only fire panel contact/Modbus input (never overrides statutory alarms).",
        "example_payload": {
            "plant_id": "PL-01",
            "zone_id": "Z01",
            "incident_type": "Coolant Spill",
            "severity": "High",
            "live_cctv_claimed": False,
        },
    },
]
