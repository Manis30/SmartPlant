"""Route persisted telemetry sentinel episodes to advisory operational cases."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import AgentFinding, IncidentCase, Plant, SourceEvent
from app.services.config_service import MissingPlantConfiguration, get_threshold_map, next_prefixed_code, valid_numeric_config
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import (
    _acquire_xact_lock,
    _find_correlatable_case,
    _link_case_source_event,
    _owner_name_for_role,
    _rank_and_persist_case_recovery_plan,
    _validate_recommendations,
    append_case_event,
    create_evidence,
    log_audit,
)

_SIGNALS = {
    "ENERGY_PEAK_RISK": ("energy", "Power demand above configured limit"),
    "POWER_FACTOR_VIOLATION": ("energy", "Power factor below configured limit"),
    "EQUIPMENT_ANOMALY": ("utilities", "Equipment readings outside configured bounds"),
}
_TYPES = tuple(f"{code}_{stage}" for code in _SIGNALS for stage in ("OPENED", "RECOVERED"))
_OWNER = "Production Line Supervisor"


def _open_case(db: Session, plant: Plant, event: SourceEvent, title: str) -> IncidentCase:
    case = IncidentCase(
        id=str(uuid.uuid4()), case_code=next_prefixed_code(db, "CS-"), plant_id=plant.id,
        title=title, cause="A sustained telemetry threshold breach needs operational investigation.",
        primary_domain=event.source_domain, domains_involved=[event.source_domain],
        affected_assets=[event.asset_id] if event.asset_id else [],
        affected_zones=[event.zone_id] if event.zone_id else [],
        affected_lines=[event.line_id] if event.line_id else [],
        status="Case Opened", severity="Medium", priority_score=0.0, priority_rank_label="Unranked",
        confidence=0.0, business_impact={"value_stage": "unavailable"},
        owner_role=_OWNER, owner_name=_owner_name_for_role(db, _OWNER, plant.id),
        next_investigation="Review the meter or equipment reading window and confirm production and maintenance context.",
        config_version=plant.config_version, is_synthetic=plant.is_synthetic,
        opened_at_utc=event.occurred_at_utc,
    )
    db.add(case)
    db.flush()
    return case


def route_telemetry_signals(db: Session, *, plant: Plant, now_utc: datetime) -> int:
    """Attach evidence once, under the coordinator's case lock and source-row locks."""
    config = get_threshold_map(db, plant.id)
    correlation = config.get("correlation_window")
    configured_window = correlation.value_num if correlation else None
    window = (
        int(configured_window) if configured_window is not None
        and valid_numeric_config("correlation_window", configured_window) and configured_window <= 86400
        else None
    )
    _acquire_xact_lock(db, "case_correlate", plant.id)
    pending = db.scalars(select(SourceEvent).where(
        SourceEvent.plant_id == plant.id, SourceEvent.is_synthetic.is_(plant.is_synthetic),
        SourceEvent.event_type.in_(_TYPES), SourceEvent.source_id.startswith("sentinel:"),
        SourceEvent.idempotency_key.startswith("sentinel:telemetry:"),
        SourceEvent.result_payload.is_(None), SourceEvent.claims_idempotency_key.is_(True),
        SourceEvent.quality_status == "good", SourceEvent.dedupe_status == "accepted",
    ).order_by(SourceEvent.occurred_at_utc, SourceEvent.id).limit(20)
        .with_for_update(skip_locked=True)).all()
    for event in pending:
        code, stage = event.event_type.rsplit("_", 1)
        domain, title = _SIGNALS[code]
        if event.source_domain != domain:
            event.result_payload = {"status": "invalid_sentinel_domain"}
            continue
        opened = stage == "OPENED"
        opener = db.scalar(select(SourceEvent).where(
            SourceEvent.plant_id == plant.id, SourceEvent.source_domain == domain,
            SourceEvent.is_synthetic.is_(plant.is_synthetic), SourceEvent.source_id == event.source_id,
            SourceEvent.event_type == f"{code}_OPENED", SourceEvent.occurred_at_utc < event.occurred_at_utc,
        ).order_by(SourceEvent.occurred_at_utc.desc(), SourceEvent.id.desc()).limit(1)) if not opened else None
        case = None
        if opener is not None and opener.case_id:
            case = db.scalar(select(IncidentCase).where(
                IncidentCase.id == opener.case_id, IncidentCase.plant_id == plant.id,
                IncidentCase.is_synthetic.is_(plant.is_synthetic), IncidentCase.status != "Closed",
            ).with_for_update())
        elif opened and window is not None and event.asset_id:
            case, _ = _find_correlatable_case(
                db, plant_id=plant.id, asset_id=event.asset_id, line_ids=[],
                now_utc=ensure_utc(event.occurred_at_utc), corr_window_s=window,
                is_synthetic=plant.is_synthetic, source_domain=domain,
            )
        created = case is None and opened
        if created:
            case = _open_case(db, plant, event, title)
        if case is None:
            event.result_payload = {"status": "no_open_episode_case"}
            continue

        _link_case_source_event(case, event)
        case.domains_involved = sorted(set(case.domains_involved or []) | {domain})
        summary = title if opened else "Telemetry returned to the configured recovery band."
        reading_evidence = event.payload.get("evidence", {})
        evidence = create_evidence(
            db, case_id=case.id, source=event.source_id, evidence_type="SENSOR",
            description=summary, unit=reading_evidence.get("unit"), quality_flag=event.quality_status,
            payload={**reading_evidence, "source_event_id": event.id}, at_utc=event.occurred_at_utc,
        )
        recommendation_id = f"REC-SEN-{event.id}"
        review_sla = config.get("sla_execution")
        review_seconds = review_sla.value_num if review_sla else None
        existing_stream = [
            rec for rec in case.recommendations or []
            if rec.get("id", "").startswith("REC-SEN-")
        ]
        # Existing episode recommendations are advisory and never anchor a work action or approval.
        if not opened and opener is not None:
            case.recommendations = [
                rec for rec in case.recommendations or [] if rec.get("id") != f"REC-SEN-{opener.id}"
            ]
        if opened and len(existing_stream) < 20 and review_seconds is not None and (
            valid_numeric_config("sla_execution", review_seconds) and review_seconds <= 604800
        ):
            case.recommendations = [*(case.recommendations or []), *_validate_recommendations([{
                "id": recommendation_id, "domain": domain, "title": "Review the measured telemetry breach",
                "reason": title + ". Inspect the retained readings and confirm load or maintenance context.",
                "evidence_ids": [evidence.evidence_code], "confidence": 1.0,
                "expected_benefit": "Determine whether authorized follow-up is warranted.",
                "risks_constraints": "Advisory evidence review only. No equipment or scheduling changes.",
                "owner_role": _OWNER, "owner_name": _owner_name_for_role(db, _OWNER, plant.id),
                "deadline_utc": (now_utc + timedelta(seconds=review_seconds)).isoformat(),
                "approval_required": False, "allowed_auto_action": False,
            }])]
        db.add(AgentFinding(
            id=str(uuid.uuid4()), case_id=case.id, domain=domain, finding_type=event.event_type,
            title=summary, summary=summary, severity="Medium" if opened else "Low", confidence=1.0,
            evidence_ids=[evidence.evidence_code], metrics={
                "source_event_id": event.id, "confidence_basis": "configured_threshold_with_persistent_observations",
            }, created_at_utc=event.occurred_at_utc,
        ))
        details = {"source_event_id": event.id, "evidence_code": evidence.evidence_code, "episode_stage": stage.lower()}
        append_case_event(
            db, case, event_kind="sentinel_evidence_attached", to_status=None, actor_role="System",
            actor_name="Deterministic Sentinel", summary=summary, details=details, at_utc=now_utc,
        )
        log_audit(
            db, plant_id=plant.id, case_id=case.id, kind="sentinel_evidence_attached",
            actor_role="System", actor_name="Deterministic Sentinel", actor_issuer="smartplant:system",
            actor_subject="telemetry-sentinel", message=summary, details=details, at_utc=now_utc,
        )
        event.result_payload = {"status": "case_opened" if created else "correlated", "case_id": case.id, **details}
        if case.recommendations or (case.business_impact or {}).get("recovery_option_plan"):
            try:
                _rank_and_persist_case_recovery_plan(db, case=case, now_utc=now_utc, source_event_id=event.id)
            except MissingPlantConfiguration as exc:
                case.business_impact = {
                    **(case.business_impact or {}),
                    "recovery_option_plan_unavailable": {"missing_configuration": exc.key, "source_event_id": event.id},
                }
            else:
                impact = dict(case.business_impact or {})
                if impact.pop("recovery_option_plan_unavailable", None) is not None:
                    case.business_impact = impact
        live_bus.emit_durable(
            db, event_type="case_opened" if created else "case_updated", plant_id=plant.id,
            case_id=case.id, source_event_id=event.id,
            data={"plant_id": plant.id, "case_id": case.id, "case_code": case.case_code},
        )
    return len(pending)
