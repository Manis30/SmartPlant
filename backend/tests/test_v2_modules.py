"""Unit & contract coverage for SmartPlant AI v2 modules (LLM gateway, sentinels, tools, compliance, energy, autonomy, edge)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict

from app.core.security import canonical_role
from app.detection.registry import detector_registry
from app.llm.providers.domo import deterministic_hash_embedding
from app.llm.providers.json_fallback import json_fallback_provider
from app.services.utilities_condition import enrich_cmms_draft_payload
from sim.generators import generate_equipment_series, generate_india_tariff
from sim.metrics import compute_suite_metrics
from sim.run import build_report


def test_role_aliases_preserve_three_portal_roles() -> None:
    assert canonical_role("Plant Admin / Technical Manager") == "Plant Manager"
    assert canonical_role("HR / Workforce Coordinator") == "Workforce Coordinator"
    assert canonical_role("Plant / Line Supervisor") == "Production Line Supervisor"
    assert canonical_role("System Administrator") is None


def test_json_fallback_repairs_once_and_falls_back_cleanly() -> None:
    class _Schema(BaseModel):
        model_config = ConfigDict(extra="forbid")
        code: str

    repaired = json_fallback_provider.parse_or_fallback(
        raw_text="not json",
        schema=_Schema,
        fallback_factory=lambda: _Schema(code="fallback"),
        repair_callback=lambda _err: '{"code": "ok"}',
    )
    assert repaired.repaired is True
    assert repaired.fallback_used is False
    assert repaired.model.code == "ok"

    fell_back = json_fallback_provider.parse_or_fallback(
        raw_text="bad",
        schema=_Schema,
        fallback_factory=lambda: _Schema(code="fallback"),
        repair_callback=lambda _err: "still bad",
    )
    assert fell_back.fallback_used is True
    assert fell_back.model.code == "fallback"


def test_deterministic_embedding_unit_normalized_and_repeatable() -> None:
    v1 = deterministic_hash_embedding("Compressor LOTO isolation procedure")
    v2 = deterministic_hash_embedding("Compressor LOTO isolation procedure")
    assert v1 == v2
    assert len(v1) == 64
    assert pytest.approx(sum(x * x for x in v1), abs=1e-3) == 1.0


def test_all_nine_sentinels_registered_and_deterministic() -> None:
    expected = {
        "energy.peak_risk",
        "energy.waste",
        "energy.power_factor",
        "utilities.anomaly",
        "utilities.leak",
        "ehs.permit_expiring",
        "workforce.cert_expiring",
        "workforce.coverage_gap",
        "data.degraded",
    }
    assert expected.issubset(set(detector_registry.codes()))
    now = datetime.now(timezone.utc)
    hits = detector_registry.get("utilities.leak").detect(
        plant_id="PL-01",
        payload={"no_load_window": True, "flow_rate": 45.0, "baseline_no_load_flow": 18.0, "quality": "good", "synthetic": True},
        now_utc=now,
    )
    assert len(hits) == 1
    assert hits[0].signal_type == "COMPRESSED_AIR_LEAK"


def test_simulator_generators_reproducible_with_same_seed() -> None:
    t1 = generate_india_tariff(seed=42)
    t2 = generate_india_tariff(seed=42)
    assert t1 == t2
    assert t1["is_synthetic"] is True

    start = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    s1 = generate_equipment_series(kind="compressor_vibration", seed=7, start_utc=start)
    s2 = generate_equipment_series(kind="compressor_vibration", seed=7, start_utc=start)
    assert s1 == s2
    rep = build_report("full", 20261215)
    assert rep["status"] == "defined_not_executed"
    assert len(rep["scenarios"]) == 18
    assert compute_suite_metrics(rep["scenarios"])["not_executed_scenarios"] == 18


def test_cmms_draft_enrichment_is_advisory_and_never_calibrated_rul() -> None:
    draft = enrich_cmms_draft_payload(
        asset_id="AC-01",
        asset_type="Air Compressor",
        required_skill="Compressor Maintenance",
        evidence_ids=["EV-1"],
    )
    assert draft["asset_class"] == "compressor"
    assert draft["calibrated_rul"] is False
    assert draft["advisory_only"] is True
    assert "LOTO_ISOLATION" in draft["permit_prerequisites"]


def test_edge_sqlite_buffer_survives_disconnect_and_flushes(tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "edge" / "collector"))
    from smartplant_edge.buffer import OfflineTelemetryBuffer
    from smartplant_edge.sources import CollectedPoint
    from smartplant_edge.client import OutboundEdgeClient
    import httpx

    buf = OfflineTelemetryBuffer(tmp_path / "edge.sqlite")
    client = OutboundEdgeClient(
        api_base_url="http://127.0.0.1:8000",
        plant_id="PL-01",
        service_token="tok-dummy",
        buffer=buf,
    )
    pt = CollectedPoint(
        sensor_id="S-AC-01-press",
        value=5.2,
        unit="bar",
        quality_flag="good",
        observed_at_utc=datetime.now(timezone.utc) - timedelta(seconds=5),
        source_protocol="opcua",
    )
    key = f"edge-{uuid4()}"
    assert client.record_point(pt, idempotency_key=key) is True
    assert client.record_point(pt, idempotency_key=key) is False  # Idempotent queue insert
    assert buf.pending_count() == 1

    transport = httpx.MockTransport(lambda _req: httpx.Response(202, json={"status": "queued"}))
    res = client.flush(transport=transport)
    assert res["sent"] == 1
    assert buf.pending_count() == 0
