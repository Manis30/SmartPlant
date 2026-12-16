from __future__ import annotations

import asyncio
import socket
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.time_utils import utcnow
from app.db.session import set_plant_scope
from app.models import EvidenceRef, IncidentCase, Plant, PlantConnector, RuleThreshold, SourceEvent
from app.models import TagMapping, TelemetryReading, UtilityAsset, Zone
from app.services import followthrough, opcua_collector


def test_opcua_pressure_reaches_one_advisory_case(worker_sessions, monkeypatch, tmp_path):
    pytest.importorskip("asyncua")
    from asyncua import ua
    from asyncua.crypto.cert_gen import setup_self_signed_certificate
    from asyncua.sync import Server
    from cryptography.x509.oid import ExtendedKeyUsageOID

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    server_uri = "urn:smartplant:opcua:test:server"
    server_key, server_cert = tmp_path / "server.pem", tmp_path / "server.der"
    client_key, client_cert = tmp_path / "client.pem", tmp_path / "client.der"
    for key, cert, uri, usage in (
        (server_key, server_cert, server_uri, ExtendedKeyUsageOID.SERVER_AUTH),
        (client_key, client_cert, "urn:example.org:FreeOpcUa:opcua-asyncio", ExtendedKeyUsageOID.CLIENT_AUTH),
    ):
        asyncio.run(setup_self_signed_certificate(
            key, cert, uri, socket.gethostname(), [usage], {"commonName": "SmartPlant Test"},
        ))

    monkeypatch.setenv("SMARTPLANT_TEST_OPCUA_CERT", str(client_cert))
    monkeypatch.setenv("SMARTPLANT_TEST_OPCUA_KEY", str(client_key))
    monkeypatch.setenv("SMARTPLANT_TEST_OPCUA_SERVER_CERT", str(server_cert))
    suffix = uuid.uuid4().hex[:10]
    plant_id, zone_id, asset_id = (f"OT-{kind}-{suffix}" for kind in ("plant", "zone", "asset"))
    sensor_id, connector_id = f"ot-pressure-{suffix}", str(uuid.uuid4())

    def station_sessions():
        session = worker_sessions()
        set_plant_scope(session, plant_id)
        return session

    monkeypatch.setattr(opcua_collector, "SessionLocal", station_sessions)
    monkeypatch.setattr(followthrough, "SessionLocal", station_sessions)

    endpoint = f"opc.tcp://127.0.0.1:{port}/smartplant/"
    server = Server()
    server.set_endpoint(endpoint)
    server.tloop.post(server.aio_obj.set_application_uri(server_uri))
    server.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    server.load_certificate(str(server_cert))
    server.load_private_key(str(server_key))
    namespace = server.register_namespace("urn:smartplant:opcua:test:station")
    node_id = ua.NodeId("Compressor1.Pressure", namespace)
    pressure = server.nodes.objects.add_variable(node_id, "Compressor1.Pressure", 6.4)

    with worker_sessions() as db:
        db.add(Plant(id=plant_id, name="OPC UA test station", short_name="OT test", manufacturing_type="Test",
                     timezone="UTC", currency_code="USD", currency_symbol="$", unit_system="metric",
                     overtime_hourly_rate=0, is_synthetic=True))
        db.flush()
        db.add_all([
            Zone(id=zone_id, plant_id=plant_id, name="Test compressor room", kind="utility"),
            PlantConnector(id=connector_id, plant_id=plant_id, name="Test simulator", enabled=True,
                           endpoint_url=endpoint, poll_interval_seconds=2,
                           client_certificate_env_var="SMARTPLANT_TEST_OPCUA_CERT",
                           private_key_env_var="SMARTPLANT_TEST_OPCUA_KEY",
                           server_certificate_env_var="SMARTPLANT_TEST_OPCUA_SERVER_CERT",
                           updated_by_role="System", updated_by_name="Integration test"),
            RuleThreshold(plant_id=plant_id, key="sentinel_telemetry_persistence_seconds", category="rule", value_num=4),
            RuleThreshold(plant_id=plant_id, key="correlation_window", category="rule", value_num=120),
        ])
        db.flush()
        db.add(UtilityAsset(id=asset_id, plant_id=plant_id, zone_id=zone_id, name="Compressor 1", asset_type="compressor"))
        db.flush()
        db.add(TagMapping(id=sensor_id, plant_id=plant_id, asset_id=asset_id, zone_id=zone_id, metric_key="press",
                          source_address=node_id.to_string(), source_protocol="OPC_UA_LIVE", connector_id=connector_id,
                          unit="bar", nominal_value=6.4, warn_lo=5.0, hysteresis=0.2, stale_after_s=60))
        db.commit()

    def poll():
        with worker_sessions() as db:
            db.get(PlantConnector, connector_id).next_poll_at_utc = None
            db.commit()
        assert opcua_collector.poll_one_due_opcua_connector()

    start = utcnow() - timedelta(seconds=10)
    try:
        with server:
            with worker_sessions() as db:
                db.add_all(TelemetryReading(
                    plant_id=plant_id, sensor_id=sensor_id, asset_id=asset_id, ts_utc=start + timedelta(seconds=i * 2),
                    value=4.5, unit="bar", quality_flag="good", source_system="synthetic_simulator", is_synthetic=True,
                ) for i in range(3))
                db.commit()
            followthrough.run_followthrough_sweep()
            with worker_sessions() as db:
                assert db.scalar(select(IncidentCase).where(IncidentCase.plant_id == plant_id)) is None
            for offset, value in enumerate((6.4, 4.8, 4.6, 4.4)):
                ts = start + timedelta(seconds=offset * 2)
                pressure.write_value(ua.DataValue(ua.Variant(value, ua.VariantType.Double), SourceTimestamp=ts))
                poll()
                poll()  # a cached OPC UA value retains its original source timestamp
                followthrough.run_followthrough_sweep()
                with worker_sessions() as db:
                    assert len(db.scalars(select(IncidentCase).where(IncidentCase.plant_id == plant_id)).all()) == (
                        1 if offset == 3 else 0
                    )
            poll()  # Replay the last low-pressure observation after the case exists.
            followthrough.run_followthrough_sweep()
            for data in (
                ua.DataValue(ua.Variant(4.0, ua.VariantType.Double), ua.StatusCode(ua.StatusCodes.BadSensorFailure),
                             SourceTimestamp=start + timedelta(seconds=7)),
                ua.DataValue(ua.Variant(4.0, ua.VariantType.Double), SourceTimestamp=utcnow() + timedelta(hours=1)),
            ):
                pressure.write_value(data)
                poll()
                followthrough.run_followthrough_sweep()
                with worker_sessions() as db:
                    assert db.get(PlantConnector, connector_id).health_status == "degraded"
        poll()  # The simulator has disconnected.
        with worker_sessions() as db:
            assert db.get(PlantConnector, connector_id).health_status == "error"
            readings = db.scalars(select(TelemetryReading).where(
                TelemetryReading.sensor_id == sensor_id, TelemetryReading.source_system == f"OPC_UA:{connector_id}",
            )
                                  .order_by(TelemetryReading.ts_utc)).all()
            assert [row.value for row in readings] == [6.4, 4.8, 4.6, 4.4, None, None]
            assert all(row.is_synthetic and row.plant_id == plant_id and row.asset_id == asset_id for row in readings)
            assert [row.quality_flag for row in readings] == ["good"] * 4 + ["comms_loss"] * 2
            assert readings[0].ts_utc == start
            assert readings[-1].ts_utc <= utcnow()
            event, = db.scalars(select(SourceEvent).where(SourceEvent.plant_id == plant_id,
                                                         SourceEvent.event_type == "EQUIPMENT_ANOMALY_OPENED")).all()
            assert event.asset_id == asset_id and event.is_synthetic and event.case_id
            assert event.payload["evidence"]["reading_ids"] == [row.id for row in readings[1:4]]
            case, = db.scalars(select(IncidentCase).where(IncidentCase.plant_id == plant_id)).all()
            assert case.id == event.case_id and case.status != "Closed"
            evidence, = db.scalars(select(EvidenceRef).where(EvidenceRef.case_id == event.case_id,
                                                            EvidenceRef.evidence_type == "SENSOR")).all()
            assert evidence.is_synthetic and evidence.payload["source_event_id"] == event.id
    finally:
        with worker_sessions() as db:
            db.get(PlantConnector, connector_id).enabled = False
            db.commit()
