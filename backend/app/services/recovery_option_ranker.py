"""Deterministic, coordinator-level ranking of existing recovery recommendations."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import ApprovalRecord, EhsIncident, Employee, EvidenceRef, IncidentCase, ProductionLine, UtilityAsset, Vendor, WorkAction
from app.services.agents.workforce_agent import evaluate_workforce_candidates
from app.services.config_service import MissingPlantConfiguration, ThresholdMap, get_action_policy, get_num_config, get_threshold_map
from app.agentic.safety_critic import RESTRICTED_ACTIONS, critique_option


RANKER_VERSION = "recovery-options-v2"
DEFAULT_WEIGHTS = {
    "production_impact": 0.30,
    "recovery_time": 0.15,
    "energy_impact": 0.10,
    "workforce_feasibility": 0.15,
    "cost": 0.10,
    "confidence": 0.10,
    "urgency": 0.10,
}
BLOCKING_QUALITY = {"missing", "stale", "bad", "invalid", "unsupported", "unsupported_boundary", "error"}


def _weights(tmap: dict[str, Any]) -> dict[str, float]:
    configured: dict[str, float] = {}
    for name, default in DEFAULT_WEIGHTS.items():
        value = get_num_config(tmap, f"recovery_rank_weight_{name}", default)
        configured[name] = min(1.0, max(0.0, value)) if math.isfinite(value) else default
    total = sum(configured.values())
    if total <= 0:
        if isinstance(tmap, ThresholdMap) and not tmap.is_synthetic:
            raise MissingPlantConfiguration(tmap.plant_id, "recovery_rank_weights")
        return dict(DEFAULT_WEIGHTS)
    return {name: value / total for name, value in configured.items()}


def _numeric(payload: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            return float(value)
    return None


def _urgency_score(recommendation: dict[str, Any], case: IncidentCase, now_utc: datetime, horizon_minutes: float) -> float:
    priority = min(1.0, max(0.0, float(case.priority_score or 0.0) / 100.0))
    deadline = recommendation.get("deadline_utc")
    if not deadline:
        return priority
    try:
        deadline_utc = ensure_utc(datetime.fromisoformat(str(deadline).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return priority
    remaining_seconds = max(0.0, (deadline_utc - ensure_utc(now_utc)).total_seconds())
    time_urgency = min(1.0, max(0.0, 1.0 - remaining_seconds / (horizon_minutes * 60.0)))
    return max(priority, time_urgency)


def _evidence_data(
    db: Session, *, case: IncidentCase, recommendation: dict[str, Any], now_utc: datetime,
    max_age_seconds: int,
) -> tuple[list[EvidenceRef], list[str], float, list[dict[str, Any]]]:
    ids = list(dict.fromkeys(recommendation.get("evidence_ids") or []))
    rows = db.scalars(select(EvidenceRef).where(EvidenceRef.evidence_code.in_(ids))).all() if ids else []
    by_id = {row.evidence_code: row for row in rows}
    blockers: list[str] = []
    quality_factor = 1.0
    evidence_summary: list[dict[str, Any]] = []
    valid_rows: list[EvidenceRef] = []
    if not ids:
        blockers.append("No supporting evidence is attached to this recommendation.")
    for evidence_id in ids:
        row = by_id.get(evidence_id)
        if row is None or row.case_id != case.id or row.is_synthetic != case.is_synthetic:
            blockers.append(f"Evidence '{evidence_id}' is missing or outside this case's scope and provenance.")
            continue
        quality = (row.quality_flag or "missing").strip().casefold()
        age = max(0.0, (ensure_utc(now_utc) - ensure_utc(row.captured_at_utc)).total_seconds())
        payload = row.payload or {}
        source_age_seconds = None
        source_timestamp = None
        for timestamp_key in ("event_ts_utc", "reading_ts_utc"):
            timestamp_value = payload.get(timestamp_key)
            if timestamp_value:
                try:
                    source_age = max(0.0, (ensure_utc(now_utc) - ensure_utc(datetime.fromisoformat(str(timestamp_value).replace("Z", "+00:00")))).total_seconds())
                    if source_age_seconds is None or source_age > source_age_seconds:
                        source_age_seconds = source_age
                        source_timestamp = timestamp_key
                except (TypeError, ValueError):
                    blockers.append(f"Evidence '{evidence_id}' has an invalid {timestamp_key}.")
        valid_rows.append(row)
        evidence_summary.append({
            "evidence_id": evidence_id,
            "type": row.evidence_type,
            "quality": row.quality_flag,
            "captured_at_utc": ensure_utc(row.captured_at_utc).isoformat(),
            "age_seconds": round(age, 1),
            "freshness": "stale" if age > max_age_seconds or (source_age_seconds is not None and source_age_seconds > max_age_seconds) else "fresh",
            "source_timestamp": source_timestamp,
            "source_age_seconds": round(source_age_seconds, 1) if source_age_seconds is not None else None,
            "source_event_id": payload.get("source_event_id"),
            "reading_ts_utc": payload.get("reading_ts_utc"),
            "source_system": payload.get("reading_source_system") or payload.get("source_system"),
            "measurement": {"value": payload.get("value"), "unit": payload.get("unit") or row.unit},
            "is_synthetic": row.is_synthetic,
        })
    freshest_by_type: dict[str, EvidenceRef] = {}
    for row in valid_rows:
        current = freshest_by_type.get(row.evidence_type)
        if current is None or ensure_utc(row.captured_at_utc) > ensure_utc(current.captured_at_utc):
            freshest_by_type[row.evidence_type] = row
    for row in freshest_by_type.values():
        quality = (row.quality_flag or "missing").strip().casefold()
        age = max(0.0, (ensure_utc(now_utc) - ensure_utc(row.captured_at_utc)).total_seconds())
        if quality in BLOCKING_QUALITY:
            blockers.append(f"Latest {row.evidence_type} evidence '{row.evidence_code}' has blocking quality '{row.quality_flag}'.")
        if age > max_age_seconds:
            blockers.append(f"Latest {row.evidence_type} evidence '{row.evidence_code}' is stale ({int(age)}s old; limit {max_age_seconds}s).")
        matching_summary = next((item for item in evidence_summary if item["evidence_id"] == row.evidence_code), {})
        if matching_summary.get("freshness") == "stale":
            blockers.append(f"Latest {row.evidence_type} source timestamp is stale or invalid.")
        if quality in {"unverified", "unknown", "partial"}:
            quality_factor = min(quality_factor, 0.65)
    return list(rows), list(dict.fromkeys(blockers)), quality_factor, evidence_summary


def _workforce_check(
    db: Session, *, case: IncidentCase, recommendation: dict[str, Any], evidence: list[EvidenceRef],
) -> tuple[bool, str | None, float]:
    """Recheck selected live candidate against current roster, skills, certs, rest and OT rules."""
    roster_evidence = next((e for e in evidence if e.evidence_type == "ROSTER"), None)
    if recommendation.get("domain") != "workforce" and not roster_evidence:
        return True, None, 1.0
    if not roster_evidence:
        return False, "Workforce option has no roster evidence.", 0.0
    payload = roster_evidence.payload or {}
    if recommendation.get("candidate_kind") == "vendor_standby_dispatch":
        vendor_id = recommendation.get("vendor_id")
        vendor = db.get(Vendor, str(vendor_id)) if vendor_id else None
        if not vendor or vendor.plant_id != case.plant_id or not vendor.active:
            return False, "Vendor is inactive, missing, or outside plant scope.", 0.0
        if not case.is_synthetic and vendor.is_synthetic:
            return False, "Synthetic vendor cannot support a live-plant recovery option.", 0.0
        current_headcount = db.scalar(select(func.count(Employee.id)).where(
            Employee.plant_id == case.plant_id,
            Employee.vendor_id == vendor.id,
            Employee.is_active.is_(True),
        )) or 0
        headroom = max(0, int(vendor.contract_headcount_cap or 0) - int(current_headcount))
        if headroom <= 0:
            return False, "Current vendor contract has no verified headcount capacity.", 0.0
        if not case.is_synthetic and payload.get("roster_fresh") is not True:
            return False, "Live workforce/vendor capacity evidence is stale or unverified.", 0.0
        return True, None, 1.0
    is_required = recommendation.get("domain") == "workforce" or bool(payload.get("need_loto"))
    if not is_required:
        return True, None, 0.5
    selected_id = payload.get("selected_employee_id")
    skill = payload.get("required_skill")
    shift = payload.get("shift_id")
    line_id = payload.get("line_id") or next(iter(case.affected_lines or []), None)
    if not selected_id or not skill or not shift:
        return False, "No currently evidenced eligible employee, skill, or shift is available.", 0.0
    if not case.is_synthetic and payload.get("roster_fresh") is not True:
        return False, "Live roster freshness is not confirmed.", 0.0
    eligible, _excluded = evaluate_workforce_candidates(
        db,
        required_skill=str(skill),
        target_shift=str(shift),
        target_line_id=line_id,
        need_loto=bool(payload.get("need_loto", False)),
        case_id=case.id,
        request_type="RECOVERY_OPTION_RANK_RECHECK",
        persist=False,
        plant_id=case.plant_id,
    )
    if not any(candidate.employee_id == selected_id for candidate in eligible):
        return False, "Selected employee no longer passes current workforce eligibility checks.", 0.0
    return True, None, 1.0


def _candidate_recommendations(db: Session, case: IncidentCase, now_utc: datetime) -> list[dict[str, Any]]:
    """Combine persisted recommendations with explicitly structured vendor options from Workforce evidence."""
    recommendations = [dict(row) for row in (case.recommendations or []) if isinstance(row, dict)]
    roster_rows = db.scalars(select(EvidenceRef).where(
        EvidenceRef.case_id == case.id,
        EvidenceRef.evidence_type == "ROSTER",
    )).all()
    vendor_candidates: dict[tuple[str, str | None, str | None], dict[str, Any]] = {}
    for roster in roster_rows:
        payload = roster.payload or {}
        risk = payload.get("staffing_risk") or {}
        raw_options = list(risk.get("recommended_options") or [])
        if payload.get("vendor_option"):
            raw_options.append(payload["vendor_option"])
        for candidate in raw_options:
            if not isinstance(candidate, dict) or candidate.get("option_type") != "vendor_standby_dispatch":
                continue
            vendor_id = str(candidate.get("vendor_id") or "")
            if not vendor_id:
                continue
            line_id = payload.get("line_id")
            shift_id = payload.get("shift_id")
            key = (vendor_id, str(line_id) if line_id else None, str(shift_id) if shift_id else None)
            digest = hashlib.sha256(f"{case.id}|{vendor_id}|{line_id}|{shift_id}".encode("utf-8")).hexdigest()[:12]
            vendor = db.get(Vendor, vendor_id)
            response_hours = candidate.get("sla_response_hours")
            if not isinstance(response_hours, (int, float)) and vendor and vendor.plant_id == case.plant_id:
                response_hours = vendor.sla_response_hours
            vendor_candidates.setdefault(key, {
                "id": f"REC-{case.case_code}-WFV-{digest}",
                "domain": "workforce",
                "candidate_kind": "vendor_standby_dispatch",
                "vendor_id": vendor_id,
                "title": f"Consider vendor standby: {candidate.get('vendor_name') or vendor_id} for {line_id or shift_id or 'plant coverage'}",
                "reason": str(candidate.get("reason") or "Workforce agent reported available vendor standby."),
                "evidence_ids": [],
                "confidence": float(candidate.get("confidence") or 0.0),
                "expected_benefit": str(candidate.get("expected_benefit") or "Vendor coverage is advisory until approved and dispatched."),
                "risks_constraints": str(candidate.get("constraints_and_risks") or "Vendor dispatch requires current approval; SmartPlant does not send vendor instructions."),
                "owner_role": str(candidate.get("owner") or "Plant Manager"),
                "owner_name": None,
                "deadline_utc": (ensure_utc(now_utc) + timedelta(hours=max(0.0, float(response_hours or 0.0)))).isoformat(),
                "approval_required": True,
                "restricted_action_type": "vendor_dispatch",
                "allowed_auto_action": False,
                "source_agent_option": "workforce_agent.recommended_options",
                "_ranker_conflict_group": f"WORKFORCE-COVER:{line_id or ''}:{shift_id or ''}",
                "vendor_capacity": {
                    "available_slots_reported": candidate.get("available_slots"),
                    "contract_cap_reported": candidate.get("cap"),
                    "sla_response_hours": candidate.get("sla_response_hours"),
                    "hourly_rate": candidate.get("hourly_rate"),
                    "capacity_evidence_timestamp_utc": ensure_utc(roster.captured_at_utc).isoformat(),
                },
                "_source_event_ids": [],
            })
            vendor_candidates[key]["evidence_ids"].append(roster.evidence_code)
            if payload.get("source_event_id"):
                vendor_candidates[key]["_source_event_ids"].append(str(payload["source_event_id"]))
            if vendor and vendor.plant_id == case.plant_id:
                headcount = db.scalar(select(func.count(Employee.id)).where(
                    Employee.plant_id == case.plant_id,
                    Employee.vendor_id == vendor.id,
                    Employee.is_active.is_(True),
                )) or 0
                vendor_candidates[key]["vendor_capacity"].update({
                    "contract_headcount_cap_current": int(vendor.contract_headcount_cap or 0),
                    "current_active_headcount": int(headcount),
                    "current_available_slots": max(0, int(vendor.contract_headcount_cap or 0) - int(headcount)),
                    "sla_response_hours_current": float(vendor.sla_response_hours or 0.0),
                    "hourly_rate_current": float(vendor.hourly_rate or 0.0),
                })
    for recommendation in recommendations:
        if recommendation.get("domain") != "workforce":
            continue
        recommendation_event_ids: set[str] = set()
        for evidence_id in recommendation.get("evidence_ids") or []:
            roster_row = next((row for row in roster_rows if row.evidence_code == evidence_id), None)
            payload = (roster_row.payload or {}) if roster_row else {}
            if payload.get("source_event_id"):
                recommendation_event_ids.add(str(payload["source_event_id"]))
        matching = next((candidate for candidate in vendor_candidates.values() if recommendation_event_ids.intersection(candidate["_source_event_ids"])), None)
        if matching:
            matching_line = next((
                (row.payload or {}).get("line_id") for row in roster_rows
                if row.evidence_code in matching["evidence_ids"] and (row.payload or {}).get("source_event_id") in recommendation_event_ids
            ), None)
            matching_shift = next((
                (row.payload or {}).get("shift_id") for row in roster_rows
                if row.evidence_code in matching["evidence_ids"] and (row.payload or {}).get("source_event_id") in recommendation_event_ids
            ), None)
            recommendation["_ranker_conflict_group"] = f"WORKFORCE-COVER:{matching_line or ''}:{matching_shift or ''}"
    recommendations.extend(vendor_candidates.values())
    return recommendations


def _extract_metrics(recommendation: dict[str, Any], evidence: list[EvidenceRef], case: IncidentCase) -> dict[str, Any]:
    payloads = [row.payload or {} for row in evidence]
    production_values = [
        n for payload in payloads
        if (n := _numeric(payload, "output_loss_uph", "output_loss_uph_estimated")) is not None
    ]
    energy_values = [n for payload in payloads if (n := _numeric(payload, "est_kwh", "estimated_kwh", "energy_savings_kwh")) is not None]
    cost_values: list[float] = []
    cost_basis = "unavailable"
    domain = recommendation.get("domain")
    if domain == "energy":
        cost_values = [n for payload in payloads if (n := _numeric(payload, "est_cost")) is not None]
        cost_basis = "energy opportunity estimate; M&V pending"
    elif domain == "workforce" and recommendation.get("candidate_kind") != "vendor_standby_dispatch":
        cost_values = [n for payload in payloads if (n := _numeric(payload, "estimated_cover_cost")) is not None]
        cost_basis = "estimated overtime/coverage cost; not actual payroll"
    elif domain == "utilities":
        event_ids = {str(payload.get("source_event_id")) for payload in payloads if payload.get("source_event_id")}
        cost_values = [
            n for option in case.options_compared or []
            if option.get("source_event_id") in event_ids
            if (n := _numeric(option, "est_cost_exposure")) is not None
        ]
        cost_basis = "estimated production/energy exposure; not verified loss"
    downtime_values = [n for payload in payloads if (n := _numeric(payload, "estimated_downtime_min", "est_downtime_min")) is not None]
    event_ids = {str(payload.get("source_event_id")) for payload in payloads if payload.get("source_event_id")}
    for compared in case.options_compared or []:
        if compared.get("source_event_id") in event_ids:
            if (n := _numeric(compared, "est_downtime_min")) is not None:
                downtime_values.append(n)
            if (n := _numeric(compared, "est_cost_exposure")) is not None:
                cost_values.append(n)
    case_impact = case.business_impact or {}
    if not production_values:
        n = _numeric(case_impact, "output_loss_uph")
        if n is not None and recommendation.get("domain") in {"utilities", "ehs"}:
            production_values.append(n)
    return {
        "production_impact": max(production_values) if production_values else None,
        "recovery_time": min(downtime_values) if downtime_values else None,
        "energy_impact": max(energy_values) if energy_values else None,
        "cost": min(cost_values) if cost_values else None,
        "cost_basis": cost_basis,
    }


def build_recovery_option_plan(db: Session, *, case: IncidentCase, now_utc: datetime) -> dict[str, Any]:
    """Validate, score, rank, and explain a case's structured domain recommendations."""
    tmap = get_threshold_map(db, case.plant_id)
    weights = _weights(tmap)
    configured_age = get_num_config(tmap, "recovery_rank_max_evidence_age_seconds", 3600.0)
    max_age_seconds = int(min(86400.0, max(60.0, configured_age))) if math.isfinite(configured_age) else 3600
    configured_recovery_minutes = get_num_config(tmap, "recovery_rank_max_recovery_minutes", 480.0)
    max_recovery_minutes = min(1440.0, max(1.0, configured_recovery_minutes)) if math.isfinite(configured_recovery_minutes) else 480.0
    options: list[dict[str, Any]] = []
    all_metrics: list[dict[str, Any]] = []
    ehs_open = db.scalars(select(EhsIncident).where(EhsIncident.case_id == case.id)).all()
    unresolved_hazard = any(not inc.hazard_cleared for inc in ehs_open)

    for rec in _candidate_recommendations(db, case, now_utc):
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        evidence, blockers, quality_factor, evidence_summary = _evidence_data(
            db, case=case, recommendation=rec, now_utc=now_utc, max_age_seconds=max_age_seconds,
        )
        for row in evidence:
            payload = row.payload or {}
            asset_id = payload.get("asset_id")
            line_id = payload.get("line_id")
            if asset_id and not db.scalar(select(UtilityAsset.id).where(UtilityAsset.id == str(asset_id), UtilityAsset.plant_id == case.plant_id)):
                blockers.append(f"Evidence asset '{asset_id}' is outside plant scope or unavailable.")
            if line_id and not db.scalar(select(ProductionLine.id).where(ProductionLine.id == str(line_id), ProductionLine.plant_id == case.plant_id)):
                blockers.append(f"Evidence line '{line_id}' is outside plant scope or unavailable.")
        domain = str(rec.get("domain") or "")
        if domain not in {"utilities", "energy", "workforce", "ehs"}:
            blockers.append("Recommendation domain is not recognized.")
        elif domain not in (case.domains_involved or []) and domain != case.primary_domain:
            blockers.append("Recommendation domain is outside this case's authorized domain scope.")
        restricted = rec.get("restricted_action_type")
        approval_required = bool(rec.get("approval_required"))
        approval_policy = None
        if approval_required:
            if restricted not in RESTRICTED_ACTIONS:
                blockers.append("Approval-required option has no recognized restricted-action type.")
            else:
                approval_policy = get_action_policy(db, case.plant_id, str(restricted))
                if not approval_policy or approval_policy.tier < 2 or not approval_policy.approver_roles:
                    blockers.append(f"Current approval policy for '{restricted}' is missing or incomplete.")
        elif restricted:
            blockers.append("Option names a restricted action but does not require approval.")
        if rec.get("allowed_auto_action") and restricted:
            blockers.append("Restricted action cannot be marked for automatic execution.")
        if unresolved_hazard and domain != "ehs":
            blockers.append("An EHS hazard in this case is not verified clear; operational work is safety-blocked.")

        workforce_ok, workforce_reason, workforce_score = _workforce_check(
            db, case=case, recommendation=rec, evidence=evidence,
        )
        if not workforce_ok:
            blockers.append(workforce_reason or "Workforce eligibility is not verified.")
        metrics = _extract_metrics(rec, evidence, case)
        event_ids = {str((row.payload or {}).get("source_event_id")) for row in evidence if (row.payload or {}).get("source_event_id")}
        value_stage = next((
            (row.payload or {}).get("value_stage") for row in evidence
            if (row.payload or {}).get("value_stage")
        ), None)
        if not value_stage:
            value_stage = next((
                row.get("value_stage") for row in (case.options_compared or [])
                if row.get("source_event_id") in event_ids and row.get("value_stage")
            ), None)
        if not value_stage and any(
            key.startswith(("est_", "estimated_"))
            for evidence_row in evidence for key in (evidence_row.payload or {})
        ):
            value_stage = "estimated"
        option = {
            "option_id": str(rec["id"]),
            "domain": domain,
            "title": str(rec.get("title") or "Untitled option"),
            "reason": str(rec.get("reason") or ""),
            "status": "blocked" if blockers else "feasible",
            "blockers": list(dict.fromkeys(blockers)),
            "evidence": evidence_summary,
            "evidence_ids": [row["evidence_id"] for row in evidence_summary],
            "affected_domains": [domain],
            "affected_assets": list(dict.fromkeys(str(p.get(k)) for e in evidence for p in [e.payload or {}] for k in ("asset_id",) if p.get(k))),
            "affected_lines": list(dict.fromkeys(str(p.get(k)) for e in evidence for p in [e.payload or {}] for k in ("line_id",) if p.get(k))) or list(case.affected_lines or []),
            "affected_zones": list(dict.fromkeys(str(p.get(k)) for e in evidence for p in [e.payload or {}] for k in ("zone_id",) if p.get(k))) or list(case.affected_zones or []),
            "confidence": round(min(1.0, max(0.0, float(rec.get("confidence") or 0.0))) * quality_factor, 4),
            "expected_benefit": rec.get("expected_benefit"),
            "value_stage": value_stage or "unavailable",
            "expected_metrics": metrics,
            "measurement_units": {
                "production_impact": "units/hour" if metrics["production_impact"] is not None else None,
                "energy_impact": "kWh" if metrics["energy_impact"] is not None else None,
                "recovery_time": "minutes" if metrics["recovery_time"] is not None else None,
                "cost": next((
                    (e.payload or {}).get("currency_code") for e in evidence
                    if (e.payload or {}).get("currency_code")
                ), (case.business_impact or {}).get("currency_code")) if metrics["cost"] is not None else None,
            },
            "cost_basis": metrics.get("cost_basis"),
            "workforce_vendor_context": next((
                (e.payload or {}).get("vendor_option") for e in evidence
                if (e.payload or {}).get("vendor_option")
            ), None),
            "candidate_source": rec.get("source_agent_option", "persisted_domain_recommendation"),
            "vendor_capacity": rec.get("vendor_capacity"),
            "risks": rec.get("risks_constraints"),
            "prerequisites": [],
            "owner": {"role": rec.get("owner_role"), "name": rec.get("owner_name")},
            "deadline_utc": rec.get("deadline_utc"),
            "approval": {
                "required": approval_required,
                "restricted_action_type": restricted,
                "policy_version": approval_policy.version if approval_policy else None,
                "required_roles": list(approval_policy.approver_roles or []) if approval_policy else [],
                "status": "required_not_requested" if approval_required else "not_required",
            },
            "action_ids": [],
            "score": None,
            "score_components": {},
            "execution_relation": "independent",
            "conflict_group": None,
        }
        option["conflict_group"] = rec.get("_ranker_conflict_group") or rec.get("conflict_group")
        linked_actions = db.scalars(select(WorkAction).where(
            WorkAction.case_id == case.id,
            WorkAction.recommendation_id == rec["id"],
        )).all()
        if not linked_actions:
            evidence_assets = {str((e.payload or {}).get("asset_id")) for e in evidence if (e.payload or {}).get("asset_id")}
            evidence_lines = {str((e.payload or {}).get("line_id")) for e in evidence if (e.payload or {}).get("line_id")}
            action_query: Any = select(WorkAction).where(
                WorkAction.case_id == case.id,
                WorkAction.domain == domain,
                WorkAction.status.notin_(["Superseded", "Failed"]),
            )
            if evidence_assets:
                action_query = action_query.where(WorkAction.asset_id.in_(evidence_assets))
            elif evidence_lines:
                action_query = action_query.where(WorkAction.line_id.in_(evidence_lines))
            else:
                action_query = None
            linked_actions = list(db.scalars(action_query).all()) if action_query is not None else []
        option["action_ids"] = [action.id for action in linked_actions]
        selected_workforce_evidence = next((
            row for row in evidence
            if row.evidence_type == "ROSTER" and (row.payload or {}).get("selected_employee_id")
        ), None)
        selected_employee_id = (selected_workforce_evidence.payload or {}).get("selected_employee_id") if selected_workforce_evidence else None
        option["actions"] = [{
            "action_id": action.id,
            "action_code": action.action_code,
            "title": action.title,
            "status": action.status,
            "requires_approval": action.requires_approval,
            "restricted_action_type": action.restricted_action_type,
            "due_utc": ensure_utc(action.due_utc).isoformat() if action.due_utc else None,
            "depends_on_action_ids": list(action.depends_on_action_ids or []),
        } for action in linked_actions]
        if not case.is_synthetic and selected_employee_id:
            for action in linked_actions:
                if action.domain in {"utilities", "workforce"} and action.employee_id and action.employee_id != selected_employee_id:
                    option["blockers"].append(
                        f"Action '{action.action_code}' assignee differs from the employee selected by current roster evidence."
                    )
                    option["status"] = "blocked"
        all_completed = bool(linked_actions) and all(action.status == "Completed" for action in linked_actions)
        if all_completed:
            option["status"] = "completed"
        else:
            active_actions = [action for action in linked_actions if action.status != "Completed"]
            actions_to_critique: list[WorkAction | None] = list(active_actions) if active_actions else [None]
            verdicts = [
                critique_option(db, case=case, recommendation=rec, now_utc=now_utc, action=action)
                for action in actions_to_critique
            ]
            option["safety_critic"] = [result.model_dump(mode="json") for result in verdicts]
            for result in verdicts:
                if result.status != "feasible":
                    option["status"] = "blocked"
                    option["blockers"].extend(issue.message for issue in result.issues
                                              if issue.message not in option["blockers"])
        for action in linked_actions:
            if action.requires_approval and (
                not approval_required or action.restricted_action_type != restricted
            ):
                option["blockers"].append(f"Linked action '{action.action_code}' approval scope does not match the recommendation.")
                option["status"] = "blocked"
            if action.status in {"Failed", "Superseded"}:
                option["blockers"].append(f"Linked action '{action.action_code}' is {action.status}; a new eligible retry plan is required.")
                option["status"] = "blocked"
            if action.requires_approval and action.status != "Completed":
                expected_policy = get_action_policy(db, case.plant_id, action.restricted_action_type or "")
                required_status = "Pending" if action.status == "Pending Approval" else "Approved"
                current_approval = db.scalar(select(ApprovalRecord).where(
                    ApprovalRecord.case_id == case.id,
                    ApprovalRecord.action_id == action.id,
                    ApprovalRecord.status == required_status,
                ).order_by(ApprovalRecord.created_at_utc.desc()))
                if current_approval:
                    option["approval"]["status"] = current_approval.status.casefold()
                if (
                    not expected_policy or expected_policy.tier < 2 or not expected_policy.approver_roles
                    or not current_approval or current_approval.policy_version != expected_policy.version
                ):
                    option["blockers"].append(f"Action '{action.action_code}' lacks a current action-bound approval state.")
                    option["status"] = "blocked"
        for action in linked_actions:
            for dependency_id in action.depends_on_action_ids or []:
                dependency = db.get(WorkAction, dependency_id)
                if not dependency or dependency.case_id != case.id:
                    option["blockers"].append(f"Action dependency '{dependency_id}' is missing or outside this case.")
                    option["status"] = "blocked"
                    continue
                option["prerequisites"].append({
                    "action_id": dependency.id,
                    "title": dependency.title,
                    "status": dependency.status,
                    "satisfied": dependency.status == "Completed",
                })
                if dependency.status in {"Failed", "Superseded"}:
                    option["blockers"].append(f"Prerequisite action '{dependency.action_code}' is {dependency.status}.")
                    option["status"] = "blocked"
                elif dependency.status != "Completed":
                    option["execution_relation"] = "sequential_after_prerequisite"
        all_metrics.append(metrics)
        options.append(option)

    # Normalize comparable numeric criteria within this case; never compare unlike units directly.
    maxima: dict[str, float] = {}
    reference_values = {
        "production_impact": get_num_config(tmap, "recovery_rank_reference_production_impact", 100.0),
        "energy_impact": get_num_config(tmap, "recovery_rank_reference_energy_impact", 1000.0),
        "cost": get_num_config(tmap, "recovery_rank_reference_cost", 10000.0),
    }
    feasible_metrics = [metrics for metrics, option in zip(all_metrics, options, strict=True) if option["status"] == "feasible"]
    for criterion in ("production_impact", "energy_impact", "cost"):
        values = [float(m[criterion]) for m in feasible_metrics if m.get(criterion) is not None and float(m[criterion]) >= 0]
        maxima[criterion] = max(values) if values else 0.0
    for option, metrics in zip(options, all_metrics, strict=True):
        components: dict[str, dict[str, Any]] = {}
        raw_scores = {
            "production_impact": min(1.0, float(metrics["production_impact"]) / reference_values["production_impact"]) if metrics["production_impact"] is not None and reference_values["production_impact"] > 0 else None,
            "recovery_time": max(0.0, 1.0 - float(metrics["recovery_time"]) / max_recovery_minutes) if metrics["recovery_time"] is not None else None,
            "energy_impact": min(1.0, float(metrics["energy_impact"]) / reference_values["energy_impact"]) if metrics["energy_impact"] is not None and reference_values["energy_impact"] > 0 else None,
            "workforce_feasibility": workforce_score if option["domain"] == "workforce" else (
                1.0 if any(e.get("type") == "ROSTER" and e.get("quality") == "good" for e in option["evidence"]) else None
            ),
            "cost": max(0.0, 1.0 - float(metrics["cost"]) / reference_values["cost"]) if metrics["cost"] is not None and reference_values["cost"] > 0 else None,
            "confidence": option["confidence"],
            "urgency": _urgency_score(option, case, now_utc, max_recovery_minutes),
        }
        numerator = 0.0
        for criterion, weight in weights.items():
            raw = raw_scores[criterion]
            available = raw is not None
            if available:
                numerator += float(raw) * weight
            components[criterion] = {
                "raw_score": round(float(raw), 4) if available else None,
                "weight": round(weight, 4),
                "weighted_contribution": round(float(raw) * weight, 4) if available else 0.0,
                "reason": (
                    f"Normalized from {metrics.get(criterion)} {option['measurement_units'].get(criterion) or ''} within this case."
                    if available and criterion in metrics and metrics.get(criterion) is not None
                    else "Revalidated selected employee/vendor feasibility against current plant records."
                    if available and criterion == "workforce_feasibility"
                    else "Uses recommendation confidence reduced by evidence quality."
                    if available and criterion == "confidence"
                    else "Uses case priority and time remaining to the option deadline."
                    if criterion == "urgency"
                    else "Not evidenced; zero contribution so missing inputs cannot improve this option's rank."
                ),
            }
        option["score_components"] = components
        if option["status"] == "feasible" and sum(weights.values()) > 0:
            option["score"] = round(100.0 * numerator / sum(weights.values()), 2)
        elif option["status"] == "feasible":
            option["blockers"].append("No comparable score components are evidenced.")
            option["status"] = "blocked"

    # Domain-provided staffing alternatives and duplicate physical work are mutually exclusive; shared reused actions are one choice.
    action_lookup = {a.id: a for a in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id)).all()}
    for index, left in enumerate(options):
        left_actions = [action_lookup[action_id] for action_id in left["action_ids"] if action_id in action_lookup]
        for right in options[index + 1:]:
            if left["domain"] != right["domain"] or set(left["action_ids"]).intersection(right["action_ids"]):
                continue
            right_actions = [action_lookup[action_id] for action_id in right["action_ids"] if action_id in action_lookup]
            pairs = [
                (a, b) for a in left_actions for b in right_actions
                if (a.asset_id, a.line_id) == (b.asset_id, b.line_id)
                and a.action_kind == b.action_kind
                and (left["domain"] != "workforce" or a.employee_id == b.employee_id)
                and a.id not in (b.depends_on_action_ids or [])
                and b.id not in (a.depends_on_action_ids or [])
            ]
            explicit_group = left.get("conflict_group") and left.get("conflict_group") == right.get("conflict_group")
            if pairs or explicit_group:
                a = pairs[0][0] if pairs else None
                target = f"{left['domain']}:{a.asset_id or ''}:{a.line_id or ''}" if a else left["conflict_group"]
                group_id = left.get("conflict_group") or "ALT-" + hashlib.sha256(target.encode("utf-8")).hexdigest()[:10]
                for option in (left, right):
                    option["conflict_group"] = group_id
                    if option["execution_relation"] == "independent":
                        option["execution_relation"] = "alternative"

    feasible = sorted(
        (option for option in options if option["status"] == "feasible"),
        key=lambda option: (-float(option["score"] or 0.0), option["domain"], option["option_id"]),
    )
    blocked = sorted((option for option in options if option["status"] == "blocked"), key=lambda option: (option["domain"], option["option_id"]))
    completed = sorted((option for option in options if option["status"] == "completed"), key=lambda option: (option["domain"], option["option_id"]))
    generated = ensure_utc(now_utc).isoformat()
    digest_input = {
        "case_id": case.id,
        "config_version": case.config_version,
        "weights": weights,
        "max_evidence_age_seconds": max_age_seconds,
        "max_recovery_minutes": max_recovery_minutes,
        "options": [{
            "id": o["option_id"], "evidence": o["evidence_ids"], "status": o["status"], "score": o["score"],
            "score_components": o["score_components"], "expected_metrics": o["expected_metrics"],
            "evidence_quality": [(item["evidence_id"], item["quality"], item["freshness"]) for item in o["evidence"]],
            "actions": o["action_ids"], "prerequisites": o["prerequisites"],
            "approval": o["approval"], "blockers": o["blockers"],
        } for o in options],
    }
    plan_id = "RPL-" + hashlib.sha256(json.dumps(digest_input, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
    recommended_sequence: list[dict[str, Any]] = []
    if feasible:
        chosen = feasible[0]
        step = 1
        for prerequisite in chosen["prerequisites"]:
            if not prerequisite["satisfied"]:
                recommended_sequence.append({
                    "step": step,
                    "action_id": prerequisite["action_id"],
                    "title": prerequisite["title"],
                    "action": "complete_prerequisite_with_existing_approval_flow",
                })
                step += 1
        recommended_sequence.append({
            "step": step,
            "option_id": chosen["option_id"],
            "action": "human_review_and_follow_through",
        })
    return {
        "plan_id": plan_id,
        "ranker_version": RANKER_VERSION,
        "generated_at_utc": generated,
        "plant_id": case.plant_id,
        "case_id": case.id,
        "config_version": case.config_version,
        "configuration": {
            "weights": weights,
            "max_evidence_age_seconds": max_age_seconds,
            "max_recovery_minutes": max_recovery_minutes,
        },
        "affected_scope": {
            "domains": list(case.domains_involved or []),
            "assets": list(case.affected_assets or []),
            "lines": list(case.affected_lines or []),
            "zones": list(case.affected_zones or []),
        },
        "ranking_method": "weighted normalized evidence; hard blockers are applied before scoring",
        "ranked_options": [{"rank": index, **option} for index, option in enumerate(feasible, start=1)],
        "blocked_options": blocked,
        "completed_options": completed,
        "recommended_option_id": feasible[0]["option_id"] if feasible else None,
        "recommended_sequence": recommended_sequence,
        "reassess_on": ["new_case_evidence", "policy_change", "workforce_change", "action_state_change", "evidence_freshness_expiry"],
    }
