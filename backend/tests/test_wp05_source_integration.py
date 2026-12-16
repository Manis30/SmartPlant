"""WP-05 source integration mapping completeness and CSV onboarding validation tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.adapters.contracts import SOURCE_INTEGRATION_MAPPINGS
from app.main import app
from app.models import Employee, Plant, ProductionLine, TagMapping
from app.seed.seeder import reset_runtime_state, seed_plant_data

REQUIRED_MAPPING_KEYS = {
    "source_key",
    "required_fields",
    "external_identifiers",
    "internal_identifiers",
    "units",
    "timezone",
    "source_timestamp",
    "ingestion_cadence",
    "quality_flags",
    "idempotency_rules",
    "authentication_requirements",
    "missing_data_behavior",
}


def test_wp05_all_8_source_mappings_complete_and_exposed_via_api(worker_sessions) -> None:
    keys = {m["source_key"] for m in SOURCE_INTEGRATION_MAPPINGS}
    assert keys == {
        "opcua_historian_telemetry",
        "energy_meter_readings",
        "mes_production_observations",
        "cmms_maintenance_records",
        "hrms_attendance_roster",
        "vendor_workforce_capacity",
        "ehs_permits_and_incidents",
        "sops_and_equipment_manuals",
    }
    for mapping in SOURCE_INTEGRATION_MAPPINGS:
        assert REQUIRED_MAPPING_KEYS.issubset(mapping.keys()), f"Missing keys in {mapping.get('source_key')}"
        assert mapping["required_fields"] and mapping["internal_identifiers"] and mapping["quality_flags"]

    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        db.commit()

    with TestClient(app) as client:
        r = client.get("/api/v1/integrations/source-mappings", headers={"X-Plant-Id": "PL-01", "X-Demo-Role": "Plant Manager"})
        assert r.status_code == 200
        assert r.json()["count"] == 8


def test_wp05_csv_onboarding_imports_label_synthetic_and_preserve_idempotency(worker_sessions) -> None:
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        line = db.scalar(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").limit(1))
        sensor = db.scalar(select(TagMapping).where(TagMapping.plant_id == "PL-01", TagMapping.connector_id.is_(None)).limit(1))
        assert line is not None and sensor is not None
        plant = db.get(Plant, "PL-01")
        assert plant is not None and plant.is_synthetic is True
        db.commit()

    ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    key_tel = f"csv-tel-{uuid4().hex[:6]}"
    key_prod = f"csv-prod-{uuid4().hex[:6]}"
    tel_csv = (
        "source_id,source_ts_utc,idempotency_key,sensor_id,value,quality_flag\n"
        f"csv-hist,{ts},{key_tel},{sensor.id},6.85,good\n"
    )
    prod_csv = (
        "source_id,source_ts_utc,idempotency_key,line_id,status,units_per_hour_actual\n"
        f"csv-mes,{ts},{key_prod},{line.id},running,92.0\n"
    )
    emp_id = f"CSV-E-{uuid4().hex[:4]}"
    roster_csv = (
        "employee_id,role,department,shift_id,employment_type,ot_week_hours,rest_hours_as_of_utc,ot_week_as_of_utc,active,weekly_off,line_id,skills,hours_since_last_shift\n"
        f"{emp_id},Technician,Maintenance,SH-A,direct,4.0,{ts},{ts},true,false,{line.id},Electrical,14.0\n"
    )

    with TestClient(app) as client:
        headers_pm = {"X-Plant-Id": "PL-01", "X-Demo-Role": "Plant Manager"}
        r_tel = client.post("/api/v1/integrations/imports/telemetry-csv", content=tel_csv, headers={**headers_pm, "Content-Type": "text/csv"})
        assert r_tel.status_code in {200, 202}, r_tel.text
        r_tel_dup = client.post("/api/v1/integrations/imports/telemetry-csv", content=tel_csv, headers={**headers_pm, "Content-Type": "text/csv"})
        assert r_tel_dup.status_code in {200, 202}

        r_prod = client.post("/api/v1/integrations/imports/production-csv", content=prod_csv, headers={**headers_pm, "Content-Type": "text/csv"})
        assert r_prod.status_code in {200, 202}, r_prod.text
        r_prod_dup = client.post("/api/v1/integrations/imports/production-csv", content=prod_csv, headers={**headers_pm, "Content-Type": "text/csv"})
        assert r_prod_dup.status_code in {200, 202}

        # Demo-mode / synthetic-plant safety gate forbids live HRMS roster mutation
        r_ros = client.post(
            "/api/v1/integrations/imports/workforce-roster-csv",
            files={"file": ("roster.csv", roster_csv.encode("utf-8"), "text/csv")},
            headers=headers_pm,
        )
        assert r_ros.status_code == 403
        assert "live-plant identity" in r_ros.json()["detail"]

    with worker_sessions() as db:
        assert db.get(Employee, emp_id) is None
