from __future__ import annotations

import hashlib
import logging
from datetime import timedelta, timezone
from typing import Any

from sqlalchemy import or_, select

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.db.session import SessionLocal
from app.models import MeterBoundary, PlantConnector, TagMapping, TelemetryReading
from app.adapters.opcua import OpcUaHistorianAdapter
from app.services.recovery_coordinator import process_utility_sensor_event

logger = logging.getLogger("smartplant.opcua")


def _connector_snapshot(connector: PlantConnector) -> dict[str, Any]:
    return {
        "id": connector.id,
        "plant_id": connector.plant_id,
        "name": connector.name,
        "endpoint_url": connector.endpoint_url,
        "poll_interval_seconds": connector.poll_interval_seconds,
        "timeout_seconds": connector.timeout_seconds,
        "security_policy": connector.security_policy,
        "security_mode": connector.security_mode,
        "username_env_var": connector.username_env_var,
        "password_env_var": connector.password_env_var,
        "client_certificate_env_var": connector.client_certificate_env_var,
        "private_key_env_var": connector.private_key_env_var,
        "server_certificate_env_var": connector.server_certificate_env_var,
    }


def poll_one_due_opcua_connector() -> bool:
    """Claim and poll one due OPC UA connector, then persist read-only tag samples."""
    now = utcnow()
    process_sensor_ids: list[str] = []
    with SessionLocal() as db:
        connector = db.scalar(
            select(PlantConnector)
            .where(
                PlantConnector.connector_type == "opcua",
                PlantConnector.enabled.is_(True),
                or_(PlantConnector.next_poll_at_utc.is_(None), PlantConnector.next_poll_at_utc <= now),
            )
            .order_by(PlantConnector.next_poll_at_utc, PlantConnector.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if not connector:
            return False
        tags = db.scalars(
            select(TagMapping)
            .where(TagMapping.plant_id == connector.plant_id, TagMapping.connector_id == connector.id)
            .order_by(TagMapping.id)
        ).all()
        line_by_asset = {
            boundary.asset_id: boundary.line_id
            for boundary in db.scalars(
                select(MeterBoundary).where(MeterBoundary.plant_id == connector.plant_id)
            ).all()
            if boundary.asset_id
        }
        snapshot = _connector_snapshot(connector)
        tag_snapshots = [
            {
                "id": tag.id,
                "asset_id": tag.asset_id,
                "line_id": line_by_asset.get(tag.asset_id),
                "source_address": tag.source_address,
                "unit": tag.unit,
                "scale_factor": tag.scale_factor,
                "lo_limit": tag.lo_limit,
                "hi_limit": tag.hi_limit,
                "stale_after_s": tag.stale_after_s,
                "rule_code": tag.rule_code,
                "config_version": tag.config_version,
            }
            for tag in tags
        ]
        connector.next_poll_at_utc = now + timedelta(seconds=connector.poll_interval_seconds)
        connector.last_attempt_at_utc = now
        connector.health_status = "connecting"
        connector.last_error_category = None
        db.commit()

    if not tag_snapshots:
        _record_connector_failure(snapshot["id"], "no_mapped_tags")
        return True

    try:
        readings = OpcUaHistorianAdapter(type("ConnectorSnapshot", (), snapshot)()).fetch_latest_readings(
            snapshot["plant_id"], tag_snapshots
        )
    except Exception as exc:
        category = type(exc).__name__.lower()[:64]
        logger.warning("OPC UA connector poll failed (connector_id=%s, category=%s)", snapshot["id"], category)
        _record_connector_failure(snapshot["id"], category)
        return True

    good_count = 0
    failed_count = 0
    actor = ActorContext(
        role="OT Connector",
        actor_name=snapshot["name"],
        plant_id=snapshot["plant_id"],
        is_synthetic_role_switch=False,
        auth_mode="integration",
        allowed_plant_ids=(snapshot["plant_id"],),
    )
    with SessionLocal() as db:
        connector = db.get(PlantConnector, snapshot["id"])
        if not connector or not connector.enabled:
            return True
        tag_by_id = {tag.id: tag for tag in db.scalars(
            select(TagMapping).where(TagMapping.connector_id == connector.id, TagMapping.plant_id == connector.plant_id)
        ).all()}
        for result in readings:
            tag = tag_by_id.get(result["sensor_id"])
            if not tag:
                failed_count += 1
                continue
            sample_ts = ensure_utc(result["ts_utc"])
            sample_quality = result["quality_flag"]
            age_s = (utcnow() - sample_ts).total_seconds()
            if age_s < -30:
                sample_quality = "comms_loss"
            elif age_s > tag.stale_after_s and sample_quality == "good":
                sample_quality = "stale"
            value = result["value"] if sample_quality == "good" or sample_quality == "out_of_range" else None
            db.add(
                TelemetryReading(
                    plant_id=connector.plant_id,
                    sensor_id=tag.id,
                    asset_id=tag.asset_id,
                    line_id=result.get("line_id"),
                    ts_utc=sample_ts,
                    value=value,
                    unit=tag.unit,
                    quality_flag=sample_quality,
                    source_system=f"OPC_UA:{connector.id}"[:64],
                    config_version=tag.config_version,
                    is_synthetic=False,
                )
            )
            db.flush()
            if sample_quality == "good":
                good_count += 1
            else:
                failed_count += 1
            if tag.rule_code:
                process_sensor_ids.append(tag.id)

        connector.last_success_at_utc = utcnow()
        connector.health_status = "healthy" if failed_count == 0 else "degraded"
        connector.last_error_category = "tag_quality_or_read_error" if failed_count else None
        db.commit()

    # The utility workflow owns its own transaction and may commit when it opens or
    # correlates a case. Run it only after the complete batch of source samples is durable.
    for sensor_id in process_sensor_ids:
        with SessionLocal() as db:
            latest = db.scalar(
                select(TelemetryReading)
                .where(TelemetryReading.plant_id == snapshot["plant_id"], TelemetryReading.sensor_id == sensor_id)
                .order_by(TelemetryReading.ts_utc.desc(), TelemetryReading.id.desc())
                .limit(1)
            )
            if latest is None:
                continue
            digest = hashlib.sha256(
                f"{sensor_id}:{latest.ts_utc.isoformat()}:{latest.value}".encode("utf-8")
            ).hexdigest()[:32]
            try:
                process_utility_sensor_event(
                    db,
                    sensor_id=sensor_id,
                    idempotency_key=f"opcua:{snapshot['id']}:{digest}"[:160],
                    now_utc=ensure_utc(latest.ts_utc),
                    actor=actor,
                    plant_id=snapshot["plant_id"],
                    source_metadata={
                        "source_id": f"opcua:{snapshot['id']}:{sensor_id}"[:120],
                        "source_ts_utc": ensure_utc(latest.ts_utc).isoformat(),
                        "schema_version": 1,
                        "is_synthetic": False,
                    },
                )
            except Exception as exc:
                db.rollback()
                logger.warning(
                    "OPC UA tag event processing failed (connector_id=%s, sensor_id=%s, category=%s)",
                    snapshot["id"],
                    sensor_id,
                    type(exc).__name__.lower()[:64],
                )
    return True


def _record_connector_failure(connector_id: str, category: str) -> None:
    with SessionLocal() as db:
        connector = db.get(PlantConnector, connector_id)
        if not connector:
            return
        connector.health_status = "error"
        connector.last_error_category = category[:64]
        db.commit()
