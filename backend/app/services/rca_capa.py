"""Cross-domain root-cause analysis (5-Whys, Ishikawa factors) and governed CAPA drafts."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, or_, select
from sqlalchemy.orm import Session

from app.agentic.investigator import investigate_case
from app.core.security import DOMAIN_LEAD_ROLE, ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    AgentFinding,
    AssetDependency,
    EhsAssuranceRecord,
    EhsIncident,
    EvidenceRef,
    IncidentCase,
    PlantKnowledgeDocument,
    SourceEvent,
    WorkAction,
)
from app.services.config_service import get_action_policy


class CauseFactor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    category: Literal[
        "equipment",
        "energy_utility",
        "workforce_skills",
        "safety_permits",
        "method_procedure",
        "measurement_data_quality",
    ]
    statement: str
    evidence_ids: list[str] = Field(default_factory=list)
    epistemic_status: Literal["observed", "hypothesis"] = "hypothesis"


class FiveWhyStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    level: int
    question: str
    finding: str
    evidence_ids: list[str] = Field(default_factory=list)
    epistemic_status: Literal["observed", "hypothesis"] = "hypothesis"


class RcaHypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str
    title: str
    epistemic_status: Literal["confirmed", "hypothesis"] = "hypothesis"
    support_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    falsifiers: list[str] = Field(default_factory=list)


class CrossDomainRcaReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_id: str
    case_code: str
    plant_id: str
    is_synthetic: bool
    observed_symptoms: list[str]
    suspected_root_causes: list[RcaHypothesis]
    confirmed_root_causes: list[RcaHypothesis]
    contributing_factors: list[CauseFactor]
    five_whys: list[FiveWhyStep]
    affected_assets: list[str]
    affected_lines: list[str]
    cross_domain_dependencies: list[dict[str, Any]]
    supporting_evidence_ids: list[str]
    contradicting_evidence_ids: list[str]
    missing_information: list[str]
    recommended_diagnostic_checks: list[str]
    historical_comparisons: list[dict[str, Any]]
    investigation_status: Literal["corroborated", "hypothesized", "insufficient_evidence"]
    causation_disclaimer: str = "Structured RCA aids investigation and does not constitute proof of causation without corroborated evidence."


class CapaDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_id: str
    case_code: str
    plant_id: str
    is_synthetic: bool
    problem_statement: str
    immediate_containment: str
    suspected_or_confirmed_cause: str
    cause_confirmed: bool
    corrective_action: str
    preventive_action: str
    responsible_role: str
    required_resources: list[str]
    dependencies: list[str]
    safety_prerequisites: list[str]
    required_approvals: list[str]
    due_utc: datetime
    verification_criteria: list[str]
    evidence_ids: list[str]
    action_id: str | None = None
    requires_post_completion_verification: Literal[True] = True
    advisory_only: Literal[True] = True


def build_cross_domain_rca(
    db: Session,
    *,
    plant_id: str,
    case_id: str,
    now_utc: datetime | None = None,
) -> CrossDomainRcaReport:
    """Build a consolidated cross-domain RCA distinguishing confirmed causes from hypotheses."""
    now = ensure_utc(now_utc or utcnow())
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if case is None:
        raise ValueError(f"Case '{case_id}' not found within plant '{plant_id}'.")

    inv = investigate_case(db, plant_id=plant_id, case_id=case_id, now_utc=now)
    sources = db.scalars(
        select(SourceEvent)
        .where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.case_id == case.id,
            SourceEvent.dedupe_status == "accepted",
        )
        .order_by(SourceEvent.occurred_at_utc.asc())
        .limit(24)
    ).all()
    findings = db.scalars(
        select(AgentFinding).where(AgentFinding.case_id == case.id).order_by(AgentFinding.created_at_utc.asc()).limit(24)
    ).all()
    ev_rows = db.scalars(
        select(EvidenceRef).where(EvidenceRef.case_id == case.id, EvidenceRef.is_synthetic.is_(case.is_synthetic)).limit(24)
    ).all()
    ev_codes = [e.evidence_code for e in ev_rows]

    symptoms = [f"[{s.source_domain}] {s.event_type} on {s.asset_id or s.line_id or s.zone_id or 'plant'} (quality={s.quality_status})" for s in sources[:8]]
    if not symptoms:
        symptoms = [f"Case opened for {case.primary_domain}: {case.title}"]

    deps: list[dict[str, Any]] = []
    if case.affected_assets:
        dep_rows = db.scalars(
            select(AssetDependency)
            .where(AssetDependency.plant_id == plant_id, AssetDependency.upstream_asset_id.in_(list(case.affected_assets)[:8]))
            .limit(16)
        ).all()
        deps = [
            {
                "upstream_asset_id": d.upstream_asset_id,
                "downstream_asset_id": d.downstream_asset_id,
                "downstream_line_id": d.downstream_line_id,
                "dependency_type": d.dependency_type,
            }
            for d in dep_rows
        ]

    # Confirmed causation ONLY if corroborated by authorized assurance investigation records on linked EHS incidents
    corroborated = db.scalars(
        select(EhsAssuranceRecord)
        .join(EhsIncident, EhsIncident.id == EhsAssuranceRecord.incident_id)
        .where(
            EhsAssuranceRecord.plant_id == plant_id,
            EhsIncident.case_id == case.id,
            EhsAssuranceRecord.record_kind == "investigation",
        )
    ).all()
    has_corroborated = any(
        isinstance(r.result, dict) and r.result.get("conclusion") == "cause_corroborated"
        for r in corroborated
    )

    confirmed: list[RcaHypothesis] = []
    suspected: list[RcaHypothesis] = []
    for hyp in inv.hypotheses:
        entry = RcaHypothesis(
            code=hyp.code,
            title=hyp.title,
            epistemic_status="confirmed" if has_corroborated else "hypothesis",
            support_evidence_ids=hyp.support_evidence_ids,
            contradicting_evidence_ids=hyp.contradicting_evidence_ids,
            falsifiers=hyp.falsifiers,
        )
        if has_corroborated and not hyp.contradicting_evidence_ids:
            confirmed.append(entry)
        else:
            suspected.append(entry)

    category_map: dict[str, Literal[
        "equipment", "energy_utility", "workforce_skills", "safety_permits", "method_procedure", "measurement_data_quality"
    ]] = {
        "utilities": "equipment",
        "energy": "energy_utility",
        "workforce": "workforce_skills",
        "ehs": "safety_permits",
    }
    factors: list[CauseFactor] = []
    for f in findings[:12]:
        cat = category_map.get((f.domain or "").lower(), "method_procedure")
        factors.append(
            CauseFactor(
                category=cat,
                statement=f.summary[:240],
                evidence_ids=[str(eid) for eid in (f.evidence_ids or []) if eid in ev_codes][:6],
                epistemic_status="observed",
            )
        )
    if any(c.quality != "good" or c.freshness != "current" for c in inv.citations):
        factors.append(
            CauseFactor(
                category="measurement_data_quality",
                statement="One or more evidence signals are stale or non-good quality, limiting deterministic attribution.",
                evidence_ids=[c.evidence_id for c in inv.citations if c.quality != "good" or c.freshness != "current"][:4],
                epistemic_status="observed",
            )
        )

    five_whys: list[FiveWhyStep] = [
        FiveWhyStep(
            level=1,
            question="What operational disruption or anomaly was observed?",
            finding=symptoms[0],
            evidence_ids=ev_codes[:3],
            epistemic_status="observed",
        ),
    ]
    if deps:
        five_whys.append(
            FiveWhyStep(
                level=2,
                question="Which connected downstream lines or equipment were exposed?",
                finding=f"Asset dependencies link {deps[0]['upstream_asset_id']} to downstream {deps[0]['downstream_line_id'] or deps[0]['downstream_asset_id']}.",
                evidence_ids=ev_codes[:2],
                epistemic_status="observed",
            )
        )
    if suspected or confirmed:
        lead_hyp = (confirmed or suspected)[0]
        five_whys.append(
            FiveWhyStep(
                level=len(five_whys) + 1,
                question="What mechanism explains the correlated signals?",
                finding=lead_hyp.title,
                evidence_ids=lead_hyp.support_evidence_ids[:4],
                epistemic_status="observed" if has_corroborated else "hypothesis",
            )
        )
    if factors:
        five_whys.append(
            FiveWhyStep(
                level=len(five_whys) + 1,
                question="What cross-domain contributing conditions were recorded?",
                finding=factors[0].statement,
                evidence_ids=factors[0].evidence_ids[:3],
                epistemic_status="observed",
            )
        )

    hist_cases = [
        {"case_id": r.record_id, "closed_at_utc": r.observed_at_utc.isoformat() if r.observed_at_utc else None}
        for r in inv.related_records
        if r.record_type == "historical_case"
    ]
    support_all = sorted({eid for h in (*confirmed, *suspected) for eid in h.support_evidence_ids})
    contra_all = sorted({eid for h in (*confirmed, *suspected) for eid in h.contradicting_evidence_ids})
    status_val: Literal["corroborated", "hypothesized", "insufficient_evidence"] = (
        "corroborated" if confirmed else "hypothesized" if suspected else "insufficient_evidence"
    )
    return CrossDomainRcaReport(
        case_id=case.id,
        case_code=case.case_code,
        plant_id=plant_id,
        is_synthetic=case.is_synthetic,
        observed_symptoms=symptoms,
        suspected_root_causes=suspected,
        confirmed_root_causes=confirmed,
        contributing_factors=factors,
        five_whys=five_whys,
        affected_assets=list(case.affected_assets or []),
        affected_lines=list(case.affected_lines or []),
        cross_domain_dependencies=deps,
        supporting_evidence_ids=support_all,
        contradicting_evidence_ids=contra_all,
        missing_information=inv.missing_evidence,
        recommended_diagnostic_checks=inv.suggested_diagnostic_checks,
        historical_comparisons=hist_cases,
        investigation_status=status_val,
    )


def generate_capa_draft(
    db: Session,
    *,
    plant_id: str,
    case_id: str,
    actor: ActorContext,
    now_utc: datetime | None = None,
    create_action: bool = False,
) -> CapaDraft:
    """
    Generate a governed CAPA draft grounded in RCA evidence & reviewed plant procedures.
    Never automatically clears hazards or closes CAPA without post-completion verification evidence.
    """
    from app.services.recovery_coordinator import (
        _create_approval_once,
        _create_work_action_once,
        _owner_name_for_role,
    )

    now = ensure_utc(now_utc or utcnow())
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if case is None:
        raise ValueError(f"Case '{case_id}' not found within plant '{plant_id}'.")

    rca = build_cross_domain_rca(db, plant_id=plant_id, case_id=case_id, now_utc=now)
    lead: RcaHypothesis | None = (
        rca.confirmed_root_causes[0]
        if rca.confirmed_root_causes
        else (rca.suspected_root_causes[0] if rca.suspected_root_causes else None)
    )
    cause_text = lead.title if lead else case.cause

    open_hazards = db.scalars(
        select(EhsIncident).where(
            EhsIncident.plant_id == plant_id,
            or_(EhsIncident.case_id == case.id, EhsIncident.zone_id.in_(case.affected_zones or [])),
            EhsIncident.hazard_cleared.is_(False),
        )
    ).all()
    sop_refs = db.scalars(
        select(PlantKnowledgeDocument.document_code)
        .where(
            PlantKnowledgeDocument.plant_id == plant_id,
            PlantKnowledgeDocument.is_active.is_(True),
            PlantKnowledgeDocument.is_synthetic.is_(case.is_synthetic),
        )
        .order_by(desc(PlantKnowledgeDocument.effective_from_utc))
        .limit(3)
    ).all()

    safety_prereqs = ["Verify energy/equipment isolation and active LOTO permit before physical inspection."]
    if open_hazards:
        safety_prereqs.append("Unresolved EHS hazard requires qualified site inspection & reinspection before clearance.")
    if sop_refs:
        safety_prereqs.append(f"Consult plant-reviewed procedures ({', '.join(sop_refs)}) marked as reference.")

    domain = (case.primary_domain or "utilities").lower()
    resp_role = DOMAIN_LEAD_ROLE.get(domain, "Production Line Supervisor")
    restricted_type = "ehs_hazard_clearance" if (domain == "ehs" or open_hazards) else "equipment_isolation"
    policy = get_action_policy(db, plant_id, restricted_type)
    approver_roles = list(policy.approver_roles) if policy and policy.approver_roles else ["Plant Manager"]
    due = now + timedelta(hours=24)

    action_id: str | None = None
    if create_action and case.status != "Closed":
        act_kind = "ehs_capa" if domain == "ehs" else "ut_restore"
        act = _create_work_action_once(
            db,
            case_id=case.id,
            domain=domain,
            action_kind=act_kind,
            title=f"CAPA: {case.title[:160]}",
            description=f"Corrective & preventive action draft for {cause_text}. Requires post-completion verification.",
            line_id=case.affected_lines[0] if case.affected_lines else None,
            asset_id=case.affected_assets[0] if case.affected_assets else None,
            owner_role=resp_role,
            owner_name=_owner_name_for_role(db, resp_role, plant_id),
            requires_approval=True,
            restricted_action_type=restricted_type,
            recommendation_id=f"capa-{case.case_code}",
            expected_benefit="Prevent recurrence through verified corrective maintenance & control update.",
            risks_constraints="; ".join(safety_prereqs),
            status="Pending Approval",
            due_utc=due,
            requester_issuer=actor.issuer,
            requester_subject=actor.subject,
            now_utc=now,
        )
        if rca.supporting_evidence_ids and not act.evidence_ids:
            act.evidence_ids = rca.supporting_evidence_ids
            db.flush()
        _create_approval_once(
            db,
            case_id=case.id,
            plan_version=policy.version if policy else 1,
            level=max(1, case.approval_level or 1),
            action_scope=act.asset_id or act.line_id or case.case_code,
            restricted_action_type=restricted_type,
            required_roles=approver_roles,
            due_utc=due,
            now_utc=now,
            action_id=act.id,
        )
        action_id = act.id

    existing_action_ids = [
        a.id
        for a in db.scalars(select(WorkAction).where(WorkAction.case_id == case.id).limit(6)).all()
    ]
    return CapaDraft(
        case_id=case.id,
        case_code=case.case_code,
        plant_id=plant_id,
        is_synthetic=case.is_synthetic,
        problem_statement=f"{case.case_code}: {rca.observed_symptoms[0]}",
        immediate_containment="Hold impacted downstream schedule changes pending supervisor safety check.",
        suspected_or_confirmed_cause=cause_text,
        cause_confirmed=bool(rca.confirmed_root_causes),
        corrective_action="Execute approved diagnostic/repair procedure on impacted asset and restore safe operating band.",
        preventive_action="Update preventive maintenance inspection interval and document operating check in SOP.",
        responsible_role=resp_role,
        required_resources=[*case.affected_assets[:3], *case.affected_lines[:3], "Qualified technician"],
        dependencies=existing_action_ids + [f"dependency:{d['upstream_asset_id']}->{d['downstream_line_id'] or d['downstream_asset_id']}" for d in rca.cross_domain_dependencies[:4]],
        safety_prerequisites=safety_prereqs,
        required_approvals=approver_roles,
        due_utc=due,
        verification_criteria=[
            "Post-action telemetry & production output remain stable within configured recovery window.",
            "EHS hazard clearance requires post-CAPA passed reinspection linked to work-log evidence.",
        ],
        evidence_ids=rca.supporting_evidence_ids,
        action_id=action_id,
    )
