"""Deterministic preflight for ranked options and human-tracked work."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.security import ActorContext
from app.core.time_utils import ensure_utc
from app.models import (
    ApprovalRecord,
    EhsIncident,
    Employee,
    EvidenceRef,
    IncidentCase,
    PermitToWorkStatus,
    ProductionLine,
    SourceEvent,
    UtilityAsset,
    Vendor,
    WorkAction,
)
from app.services.config_service import MissingPlantConfiguration, get_action_policy, get_threshold_map, valid_numeric_config

RESTRICTED_ACTIONS = frozenset({
    "equipment_isolation", "overtime", "schedule_change", "reassignment",
    "repair_execution", "ehs_hazard_clearance", "vendor_dispatch",
})
_PHYSICAL = {"equipment_isolation", "repair_execution"}
_KNOWN_KINDS = frozenset({
    "ut_restore", "wf_assign", "wf_replace", "ehs_capa", "schedule_recheck",
    "en_tou_shift", "en_standby_cut", "en_air_leak_repair", "en_pf_correction",
})
_PROHIBITED = frozenset({
    "plc_write", "scada_control", "scada_write", "interlock_override", "fire_system_change", "cctv_stream",
})


class SafetyIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str
    severity: Literal["block", "review"]
    source: str
    message: str
    evidence_ids: list[str] = Field(default_factory=list)


class SafetyVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["feasible", "blocked", "needs_review"]
    issues: list[SafetyIssue]
    policy_version: int = 1
    rule_version: str = "deterministic_v2"
    evaluated_evidence_ids: list[str] = Field(default_factory=list)


class ExecutionAuthorization(BaseModel):
    """Fail-closed execution contract binding case, option, action params, snapshot hash, policy, approval, and Safety Critic."""

    model_config = ConfigDict(extra="forbid", strict=True)

    plant_id: str
    case_id: str
    option_id: str | None = None
    action_id: str
    action_kind: str
    restricted_action_type: str | None = None
    plan_snapshot_hash: str
    action_param_hash: str
    approval_id: str | None = None
    approval_status: Literal["Approved", "NotRequired"]
    autonomy_mode: Literal["shadow", "supervised", "auto"] = "supervised"
    safety_verdict: Literal["feasible"]
    policy_version: int
    rule_version: str = "deterministic_v2"
    idempotency_key: str
    authorized_by_role: str
    authorized_by_subject: str | None = None
    authorized_at_utc: datetime
    expires_at_utc: datetime
    advisory_only: Literal[True] = True


def action_param_hash(action: WorkAction) -> str:
    """Canonical SHA-256 hash of mutable execution parameters for an action."""
    payload = {
        "action_kind": action.action_kind,
        "restricted_action_type": action.restricted_action_type,
        "asset_id": action.asset_id,
        "line_id": action.line_id,
        "employee_id": action.employee_id,
        "requires_loto": action.requires_loto,
        "title": action.title,
        "description": action.description,
        "due_utc": ensure_utc(action.due_utc).isoformat() if action.due_utc else None,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _evidence_issues(db: Session, case: IncidentCase, ids: list[str], now: datetime) -> list[SafetyIssue]:
    if len(ids) > 64:
        return [SafetyIssue(code="evidence_limit", severity="block", source="case_evidence",
                            message="The cited evidence exceeds the review limit.")]
    config = get_threshold_map(db, case.plant_id)
    setting = config.get("recovery_rank_max_evidence_age_seconds")
    limit = setting.value_num if setting else None
    configured = limit is not None and valid_numeric_config("recovery_rank_max_evidence_age_seconds", limit)
    if not ids:
        return [SafetyIssue(code="missing_evidence", severity="review", source="case_evidence",
                            message="The action needs case-bound evidence before work.")]
    rows = {row.evidence_code: row for row in db.scalars(select(EvidenceRef).join(IncidentCase).where(
        IncidentCase.plant_id == case.plant_id, IncidentCase.id == case.id, EvidenceRef.evidence_code.in_(ids),
        EvidenceRef.is_synthetic.is_(case.is_synthetic),
    ))}
    issues: list[SafetyIssue] = []
    if not configured and not case.is_synthetic:
        issues.append(SafetyIssue(code="missing_freshness_policy", severity="review", source="plant_configuration",
                                  message="Configure the permitted evidence age for this plant."))
    source_ids = {row.payload["source_event_id"] for row in rows.values()
                  if isinstance((row.payload or {}).get("source_event_id"), str)}
    sources = {row.id: row for row in db.scalars(select(SourceEvent).where(
        SourceEvent.id.in_(source_ids), SourceEvent.plant_id == case.plant_id, SourceEvent.case_id == case.id,
        SourceEvent.is_synthetic.is_(case.is_synthetic), SourceEvent.dedupe_status == "accepted",
    ))} if source_ids else {}
    for code in ids:
        row = rows.get(code)
        if row is None:
            issues.append(SafetyIssue(code="evidence_scope_unverified", severity="block", source="case_evidence",
                                      message="Cited evidence could not be verified for this case and data provenance.",
                                      evidence_ids=[code]))
            continue
        source_id = (row.payload or {}).get("source_event_id")
        source = sources.get(source_id) if isinstance(source_id, str) else None
        if source_id and (source is None or source.quality_status != "good"):
            issues.append(SafetyIssue(code="source_scope_or_quality_unverified", severity="block", source="source_event",
                                      message="A cited source event has unverified scope or quality.", evidence_ids=[code]))
        if case.is_synthetic:
            continue
        timestamps = [ensure_utc(row.captured_at_utc)]
        invalid_time = False
        if source:
            timestamps.append(ensure_utc(source.occurred_at_utc))
        for key in ("event_ts_utc", "reading_ts_utc", "observed_at_utc"):
            value = (row.payload or {}).get(key)
            if value is None:
                continue
            try:
                observed = datetime.fromisoformat(value)
                if observed.utcoffset() is None:
                    raise ValueError
                timestamps.append(ensure_utc(observed))
            except (TypeError, ValueError):
                invalid_time = True
        max_age = min(limit, 86400) if configured and limit is not None else None
        if invalid_time or any(
            (now - value).total_seconds() < 0 or (max_age is not None and (now - value).total_seconds() > max_age)
            for value in timestamps
        ):
            issues.append(SafetyIssue(code="evidence_time_invalid_or_stale", severity="block", source="case_evidence",
                                      message="Decision evidence is stale or has an invalid observation time.", evidence_ids=[code]))
        if (row.quality_flag or "").strip().casefold() != "good":
            issues.append(SafetyIssue(code="evidence_quality_not_good", severity="block", source="case_evidence",
                                      message="Decision evidence does not have good quality.", evidence_ids=[code]))
    return issues


def critique_option(
    db: Session, *, case: IncidentCase, recommendation: dict, now_utc: datetime,
    action: WorkAction | None = None,
) -> SafetyVerdict:
    issues: list[SafetyIssue] = []

    def add(code: str, source: str, message: str, severity: Literal["block", "review"] = "block"):
        issues.append(SafetyIssue(code=code, severity=severity, source=source, message=message))

    domain = action.domain if action else recommendation.get("domain")
    restricted = action.restricted_action_type if action else recommendation.get("restricted_action_type")
    approval = action.requires_approval if action else recommendation.get("approval_required")
    policy_version = 1
    now = ensure_utc(now_utc)
    if domain not in {"utilities", "energy", "workforce", "ehs"}:
        add("unknown_domain", "case", "Action domain is unknown.")
    elif domain != case.primary_domain and domain not in (case.domains_involved or []):
        add("case_domain_mismatch", "case", "Action domain is outside the case scope.")
    if action and (action.case_id != case.id or action.is_synthetic != case.is_synthetic):
        add("action_scope_mismatch", "work_action", "Action and case have different scope or data provenance.")
    if action and action.action_kind not in _KNOWN_KINDS and not case.is_synthetic:
        add("unknown_action_kind", "work_action", "Action kind is not registered for live work.")
    if (action and action.action_kind in _PROHIBITED) or restricted in _PROHIBITED:
        add("prohibited_control", "action_policy", "Advisory-only policy prohibits control or surveillance operations.")
    if recommendation.get("solver_status") in {"INFEASIBLE", "MODEL_INVALID"} or recommendation.get("independent_check_ok") is False:
        add("solver_or_independent_check_failed", "optimization_checker", "Independent deterministic check rejected this schedule or resource plan.")
    if restricted and (restricted not in RESTRICTED_ACTIONS or not approval):
        add("unknown_or_ungated_restriction", "action_policy", "The restriction is unknown or is missing an approval gate.")
    elif approval:
        policy = get_action_policy(db, case.plant_id, restricted) if restricted else None
        if policy is not None:
            policy_version = int(policy.version)
        if policy is None or policy.tier < 2 or not policy.approver_roles or (not case.is_synthetic and not policy.executor_roles):
            add("restricted_policy_unavailable", "action_policy", "A current restricted-action policy with authorized roles is required.")
        if action is None and not case.is_synthetic:
            add("action_binding_unavailable", "work_action", "Bind a specific action before this restricted option can proceed.", "review")
    ids = list(dict.fromkeys([*(recommendation.get("evidence_ids") or ()), *((action.evidence_ids or []) if action else ())]))
    if not case.is_synthetic or not action:
        issues.extend(_evidence_issues(db, case, ids, now))

    if not case.is_synthetic:
        physical = restricted in _PHYSICAL or (action is not None and action.action_kind in {"ut_restore", "en_air_leak_repair", "en_pf_correction"})
        hazard = db.scalar(select(EhsIncident.id).where(
            EhsIncident.plant_id == case.plant_id,
            or_(
                EhsIncident.case_id == case.id,
                EhsIncident.line_id.in_(case.affected_lines or []),
                EhsIncident.zone_id.in_(case.affected_zones or []),
            ),
            EhsIncident.is_synthetic.is_(False), EhsIncident.hazard_cleared.is_(False),
        ).limit(1))
        if hazard and (physical or restricted in {"schedule_change", "vendor_dispatch", "reassignment", "overtime"}):
            add("unresolved_hazard", "ehs_incident", "Unresolved safety evidence blocks operational work.")
        if action:
            if action.asset_id and not db.scalar(select(UtilityAsset.id).where(
                UtilityAsset.plant_id == case.plant_id, UtilityAsset.id == action.asset_id,
            )):
                add("asset_scope_mismatch", "work_action", "The action asset is outside plant scope.")
            if action.line_id and not db.scalar(select(ProductionLine.id).where(
                ProductionLine.plant_id == case.plant_id, ProductionLine.id == action.line_id,
                ProductionLine.is_synthetic.is_(False),
            )):
                add("line_scope_mismatch", "work_action", "The action line is outside live plant scope.")
            if physical or action.requires_loto is True:
                _check_live_permit(db, case, action, now, add)
            if physical and not action.employee_id:
                add("assignee_unavailable", "work_action", "Physical follow-up needs a verified assigned worker.")
            if action.employee_id:
                _check_live_worker(db, case, action, now, add)
        elif physical:
            add("permit_scope_unverified", "permit_mirror", "A scoped action is needed to evaluate permit and LOTO evidence.", "review")
        _check_compliance_rules(db, plant_id=case.plant_id, domain=domain, physical=physical, now=now, add=add)
    status: Literal["feasible", "blocked", "needs_review"] = (
        "blocked" if any(item.severity == "block" for item in issues)
        else "needs_review" if issues else "feasible"
    )
    return SafetyVerdict(
        status=status,
        issues=issues,
        policy_version=policy_version,
        evaluated_evidence_ids=ids,
    )


def build_execution_authorization(
    db: Session,
    *,
    case: IncidentCase,
    action: WorkAction,
    actor: ActorContext,
    now_utc: datetime,
    kill_switch_check: bool = True,
    is_agent_execution: bool = False,
) -> ExecutionAuthorization:
    """Validate case state, Safety Critic, kill switch, autonomy mode, policy version, and approval freshness before execution."""
    from app.agentic.autonomy import is_execution_halted
    from app.services.recovery_coordinator import _action_plan_snapshot_hash

    now = ensure_utc(now_utc)
    if action.case_id != case.id or action.is_synthetic != case.is_synthetic:
        raise ValueError("Execution authorization denied: action and case scope mismatch.")
    if case.status == "Closed":
        raise ValueError("Execution authorization denied: incident case is Closed.")
    if action.action_kind in _PROHIBITED or action.restricted_action_type in _PROHIBITED:
        raise ValueError("Advisory-only policy blocks control writes or camera surveillance actions.")

    if kill_switch_check:
        halted, reason = is_execution_halted(
            db,
            plant_id=case.plant_id,
            domain=action.domain,
            action_kind=action.restricted_action_type or action.action_kind,
        )
        if halted:
            raise ValueError(f"Execution halted by safety kill switch: {reason}")

    snapshot_hash = _action_plan_snapshot_hash(action)
    param_hash = action_param_hash(action)
    policy_key = action.restricted_action_type or action.action_kind
    policy = get_action_policy(db, case.plant_id, policy_key)
    policy_version = int(policy.version) if policy is not None else 1
    raw_mode = (getattr(policy, "autonomy_mode", None) or "supervised").strip().lower()
    autonomy_mode: Literal["shadow", "supervised", "auto"] = (
        raw_mode if raw_mode in {"shadow", "supervised", "auto"} else "supervised"  # type: ignore[assignment]
    )
    if is_agent_execution and autonomy_mode == "shadow":
        raise ValueError(f"Autonomy mode 'shadow' blocks agent-initiated side effects for '{policy_key}'.")

    needs_approval = bool(action.requires_approval or (action.restricted_action_type in RESTRICTED_ACTIONS))
    approval_id: str | None = None
    approval_status: Literal["Approved", "NotRequired"] = "NotRequired"
    expires_at = now + timedelta(minutes=15)
    if needs_approval:
        approved_rec = db.scalar(
            select(ApprovalRecord).where(
                ApprovalRecord.action_id == action.id,
                ApprovalRecord.status == "Approved",
            )
        )
        if not approved_rec or not approved_rec.plan_snapshot_hash:
            raise ValueError(
                f"Backend tool policy blocks '{action.restricted_action_type or 'restricted'}' without an action-bound approval."
            )
        if not policy or policy.tier < 2 or not policy.approver_roles or approved_rec.policy_version != policy.version:
            raise ValueError("Current restricted-action policy is missing or changed after approval.")
        if approved_rec.plan_snapshot_hash != snapshot_hash:
            raise ValueError("Action details changed after approval. Request approval for the current action plan.")
        if approved_rec.due_utc is not None:
            due = ensure_utc(approved_rec.due_utc)
            if due < now:
                raise ValueError("Action approval has expired; request fresh approval before execution.")
            if due < expires_at:
                expires_at = due
        approval_id = approved_rec.id
        approval_status = "Approved"

    rec_payload: dict[str, Any] = {
        "domain": action.domain,
        "restricted_action_type": action.restricted_action_type,
        "approval_required": needs_approval,
        "evidence_ids": list(action.evidence_ids or []),
    }
    verdict = critique_option(db, case=case, recommendation=rec_payload, now_utc=now, action=action)
    if verdict.status != "feasible":
        reasons = "; ".join(issue.message for issue in verdict.issues) or verdict.status
        raise ValueError(f"Execution blocked by Safety Critic ({verdict.status}): {reasons}")

    idem_key = hashlib.sha256(
        f"{case.plant_id}:{case.id}:{action.id}:{snapshot_hash}:{param_hash}:{policy_version}".encode("utf-8")
    ).hexdigest()[:48]

    return ExecutionAuthorization(
        plant_id=case.plant_id,
        case_id=case.id,
        option_id=action.recommendation_id,
        action_id=action.id,
        action_kind=action.action_kind,
        restricted_action_type=action.restricted_action_type,
        plan_snapshot_hash=snapshot_hash,
        action_param_hash=param_hash,
        approval_id=approval_id,
        approval_status=approval_status,
        autonomy_mode=autonomy_mode,
        safety_verdict="feasible",
        policy_version=policy_version,
        rule_version=verdict.rule_version,
        idempotency_key=idem_key,
        authorized_by_role=actor.role,
        authorized_by_subject=actor.subject,
        authorized_at_utc=now,
        expires_at_utc=expires_at,
    )


def _check_compliance_rules(db: Session, *, plant_id: str, domain: str | None, physical: bool, now: datetime, add) -> None:
    from app.services.compliance_service import get_active_reviewed_rule

    categories: list[str] = []
    if domain == "workforce":
        categories.extend(["working_hours", "rest_period", "overtime_cap"])
    elif physical or domain == "ehs":
        categories.append("permit_required_for")
    for category in categories:
        reviewed, has_draft = get_active_reviewed_rule(db, plant_id=plant_id, category=category, now_utc=now)
        if has_draft and reviewed is None:
            add(
                "unreviewed_compliance_rule",
                "compliance_rules",
                f"Compliance rule category '{category}' has unreviewed draft parameters requiring site review.",
                "review",
            )


def _check_live_permit(db, case, action, now, add) -> None:
    from app.services.agents.workforce_agent import asset_skill_requirement

    need_loto = action.requires_loto is not False
    if action.asset_id:
        try:
            _, current_loto = asset_skill_requirement(db, case.plant_id, action.asset_id)
            need_loto = need_loto or current_loto
        except MissingPlantConfiguration:
            add("asset_safety_requirements_missing", "plant_configuration", "Configure the current asset safety requirements.", "review")
    through = max(now, ensure_utc(action.due_utc)) if action.due_utc else now
    permits = db.scalars(select(PermitToWorkStatus).where(
        PermitToWorkStatus.plant_id == case.plant_id, PermitToWorkStatus.case_id == case.id,
        PermitToWorkStatus.is_synthetic.is_(False), PermitToWorkStatus.asset_id == action.asset_id,
        PermitToWorkStatus.status == "active", PermitToWorkStatus.expires_at_utc > now,
        PermitToWorkStatus.expires_at_utc >= through,
    ).order_by(PermitToWorkStatus.source_updated_at_utc.desc()).limit(24)).all() if action.asset_id else []
    permits = [
        row for row in permits
        if 0 <= (now - ensure_utc(row.source_updated_at_utc)).total_seconds() <= 300
        and (row.line_id is None or row.line_id == action.line_id)
    ]
    if not permits:
        add("permit_missing_stale_or_expired", "permit_mirror", "A current, active asset-bound permit with a known future expiry is required.")
    elif need_loto and not any(
        row.loto_state == "verified_applied" and row.loto_observed_at_utc is not None
        and 0 <= (now - ensure_utc(row.loto_observed_at_utc)).total_seconds() <= 300
        for row in permits
    ):
        add("loto_unverified", "permit_mirror", "A fresh site-attested LOTO observation is required.")


def _check_live_worker(db, case, action, now, add) -> None:
    from app.services.recovery_coordinator import _assert_live_action_assignee_eligible

    try:
        _assert_live_action_assignee_eligible(db, action=action, case=case, now_utc=now)
    except (MissingPlantConfiguration, ValueError):
        add("worker_eligibility_unverified", "current_roster", "Current worker skill, certification, availability, rest, or overtime eligibility could not be confirmed.")
    employee = db.scalar(select(Employee).where(
        Employee.id == action.employee_id, Employee.plant_id == case.plant_id, Employee.is_synthetic.is_(False),
    ))
    if employee is None:
        add("worker_scope_unverified", "current_roster", "A same-plant live worker record is required.")
        return
    config = get_threshold_map(db, case.plant_id)
    age_setting = config.get("workforce_roster_max_age_seconds")
    max_age = age_setting.value_num if age_setting else None
    current_window = max_age is not None and valid_numeric_config("workforce_roster_max_age_seconds", max_age)
    if (
        not current_window or max_age is None or employee.recovery_assignable_minutes is None
        or employee.recovery_assignable_minutes <= 0 or employee.recovery_capacity_as_of_utc is None
        or not 0 <= (now - ensure_utc(employee.recovery_capacity_as_of_utc)).total_seconds() <= max_age
    ):
        add("work_capacity_unverified", "current_roster", "A fresh positive site-reported work capacity is required.")
    if employee.employment_type == "contractor":
        vendor = db.scalar(select(Vendor).where(
            Vendor.id == employee.vendor_id, Vendor.plant_id == case.plant_id,
            Vendor.active.is_(True), Vendor.is_synthetic.is_(False),
        ))
        if vendor is None:
            add("vendor_unverified", "vendor_capacity", "The assigned contractor has no active same-plant vendor.")
            return
        if (
            not current_window or max_age is None
            or vendor.capacity_observed_at_utc is None
            or not 0 <= (now - ensure_utc(vendor.capacity_observed_at_utc)).total_seconds() <= max_age
        ):
            add("vendor_capacity_stale", "vendor_capacity", "A current vendor capacity observation is required.")
        deployed = db.scalar(select(func.count(Employee.id)).where(
            Employee.plant_id == case.plant_id, Employee.vendor_id == vendor.id,
            Employee.is_active.is_(True), Employee.is_synthetic.is_(False),
        )) or 0
        if deployed > (vendor.contract_headcount_cap or 0):
            add("vendor_capacity_exceeded", "vendor_capacity", "Assigned contractor exceeds current vendor capacity.")
