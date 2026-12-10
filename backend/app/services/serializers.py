from __future__ import annotations

from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.time_utils import to_plant_local_iso
from app.models import (
    AgentFinding,
    Alarm,
    ApprovalRecord,
    CaseEvent,
    CaseImpactEntry,
    EnergyBaselineMv,
    EvidenceRef,
    IncidentCase,
    Plant,
    ProductionLine,
    ProductionOrder,
    UtilityAsset,
    VerificationRecord,
    WorkAction,
    WorkforceCandidateEval,
)


def serialize_case_summary(
    c: IncidentCase,
    tz: str,
    currency_code: str = "INR",
    currency_symbol: str = "₹",
) -> dict[str, Any]:
    return {
        "id": c.id,
        "plant_id": c.plant_id,
        "case_code": c.case_code,
        "currency_code": currency_code,
        "currency_symbol": currency_symbol,
        "title": c.title,
        "cause": c.cause,
        "primary_domain": c.primary_domain,
        "domains_involved": c.domains_involved,
        "affected_zones": c.affected_zones,
        "affected_lines": c.affected_lines,
        "affected_assets": c.affected_assets,
        "severity": c.severity,
        "status": c.status,
        "priority_score": c.priority_score,
        "priority_rank_label": c.priority_rank_label,
        "priority_breakdown": c.priority_breakdown,
        "confidence": c.confidence,
        "business_impact": c.business_impact,
        "owner_role": c.owner_role,
        "owner_name": c.owner_name,
        "ack_status": c.ack_status,
        "ack_due_utc": c.ack_due_utc.isoformat() if c.ack_due_utc else None,
        "ack_due_local": to_plant_local_iso(c.ack_due_utc, tz),
        "ack_at_local": to_plant_local_iso(c.ack_at_utc, tz),
        "approval_level": c.approval_level,
        "revision_count": c.revision_count,
        "verification_attempts": c.verification_attempts,
        "verification_failures": c.verification_failures,
        "escalated": c.escalated,
        "plant_head_hold": c.plant_head_hold,
        "equipment_recovered": c.equipment_recovered,
        "production_recovered": c.production_recovered,
        "next_investigation": c.next_investigation,
        "is_emergency": c.is_emergency,
        "opened_at_utc": c.opened_at_utc.isoformat(),
        "opened_at_local": to_plant_local_iso(c.opened_at_utc, tz),
        "closed_at_local": to_plant_local_iso(c.closed_at_utc, tz),
        "config_version": c.config_version,
        "llm_narrative": c.llm_narrative,
        "recommendations": c.recommendations or [],
        "options_compared": c.options_compared or [],
        "is_synthetic": c.is_synthetic,
    }


def serialize_case_detail(db: Session, c: IncidentCase, tz: str) -> dict[str, Any]:
    from app.services.impact_ledger import recalculate_case_impact_ledger, serialize_case_impact_ledger
    from app.services.recovery_coordinator import AGENT_TOOLS_POLICY

    plant = db.get(Plant, c.plant_id)
    currency_code = plant.currency_code if plant else "INR"
    currency_symbol = plant.currency_symbol if plant else "₹"
    data = serialize_case_summary(c, tz, currency_code=currency_code, currency_symbol=currency_symbol)
    data["plant_name"] = plant.name if plant else c.plant_id
    data["plant_timezone"] = tz
    data["agent_tools_policy"] = AGENT_TOOLS_POLICY
    events = db.scalars(
        select(CaseEvent).where(CaseEvent.case_id == c.id).order_by(CaseEvent.seq)
    ).all()
    findings = db.scalars(
        select(AgentFinding).where(AgentFinding.case_id == c.id).order_by(AgentFinding.created_at_utc)
    ).all()
    approvals = db.scalars(
        select(ApprovalRecord).where(ApprovalRecord.case_id == c.id).order_by(ApprovalRecord.created_at_utc)
    ).all()
    actions = db.scalars(
        select(WorkAction).where(WorkAction.case_id == c.id).order_by(WorkAction.created_at_utc)
    ).all()
    verifs = db.scalars(
        select(VerificationRecord)
        .where(VerificationRecord.case_id == c.id)
        .order_by(VerificationRecord.attempt, VerificationRecord.domain)
    ).all()
    evidence = db.scalars(
        select(EvidenceRef).where(EvidenceRef.case_id == c.id).order_by(EvidenceRef.captured_at_utc)
    ).all()
    mvs = db.scalars(
        select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == c.id)
    ).all()
    wf_evals = db.scalars(
        select(WorkforceCandidateEval)
        .where(WorkforceCandidateEval.case_id == c.id)
        .order_by(desc(WorkforceCandidateEval.eligible), desc(WorkforceCandidateEval.rank_score))
    ).all()
    alarms = db.scalars(select(Alarm).where(Alarm.plant_id == c.plant_id, Alarm.case_id == c.id)).all()
    lines = (
        db.scalars(
            select(ProductionLine).where(ProductionLine.plant_id == c.plant_id, ProductionLine.id.in_(c.affected_lines))
        ).all()
        if c.affected_lines
        else []
    )
    orders = (
        db.scalars(
            select(ProductionOrder).where(ProductionOrder.plant_id == c.plant_id, ProductionOrder.line_id.in_(c.affected_lines))
        ).all()
        if c.affected_lines
        else []
    )
    assets = (
        db.scalars(
            select(UtilityAsset).where(UtilityAsset.plant_id == c.plant_id, UtilityAsset.id.in_(c.affected_assets))
        ).all()
        if c.affected_assets
        else []
    )

    data["timeline"] = [
        {
            "seq": e.seq,
            "event_kind": e.event_kind,
            "from_status": e.from_status,
            "to_status": e.to_status,
            "actor_role": e.actor_role,
            "actor_name": e.actor_name,
            "summary": e.summary,
            "details": e.details,
            "created_at_utc": e.created_at_utc.isoformat(),
            "created_at_local": to_plant_local_iso(e.created_at_utc, tz),
        }
        for e in events
    ]
    data["findings"] = [
        {
            "id": f.id,
            "domain": f.domain,
            "finding_type": f.finding_type,
            "title": f.title,
            "summary": f.summary,
            "severity": f.severity,
            "confidence": f.confidence,
            "evidence_ids": f.evidence_ids,
            "metrics": f.metrics,
            "is_deterministic": f.is_deterministic,
            "created_at_local": to_plant_local_iso(f.created_at_utc, tz),
        }
        for f in findings
    ]
    data["approvals"] = [
        {
            "id": a.id,
            "plan_version": a.plan_version,
            "level": a.level,
            "action_scope": a.action_scope,
            "restricted_action_type": a.restricted_action_type,
            "required_roles": a.required_roles,
            "status": a.status,
            "decided_by_role": a.decided_by_role,
            "decided_by_name": a.decided_by_name,
            "decision_comment": a.decision_comment,
            "due_local": to_plant_local_iso(a.due_utc, tz),
            "decided_at_local": to_plant_local_iso(a.decided_at_utc, tz),
        }
        for a in approvals
    ]
    data["actions"] = [
        {
            "id": a.id,
            "action_code": a.action_code,
            "domain": a.domain,
            "action_kind": a.action_kind,
            "title": a.title,
            "description": a.description,
            "asset_id": a.asset_id,
            "line_id": a.line_id,
            "employee_id": a.employee_id,
            "owner_role": a.owner_role,
            "owner_name": a.owner_name,
            "requires_approval": a.requires_approval,
            "restricted_action_type": a.restricted_action_type,
            "status": a.status,
            "notes": a.notes,
            "evidence_ids": a.evidence_ids,
            "recommendation_id": a.recommendation_id,
            "expected_benefit": a.expected_benefit,
            "risks_constraints": a.risks_constraints,
            "confidence": a.confidence,
            "auto_executed": a.auto_executed,
            "retry_count": a.retry_count,
            "started_at_local": to_plant_local_iso(a.started_at_utc, tz),
            "completed_at_local": to_plant_local_iso(a.completed_at_utc, tz),
            "due_local": to_plant_local_iso(a.due_utc, tz),
        }
        for a in actions
    ]
    data["verifications"] = [
        {
            "id": v.id,
            "attempt": v.attempt,
            "domain": v.domain,
            "check_category": v.check_category,
            "status": v.status,
            "checks": v.checks,
            "explanation": v.explanation,
            "verified_at_local": to_plant_local_iso(v.verified_at_utc, tz),
        }
        for v in verifs
    ]
    data["evidence"] = [
        {
            "id": e.id,
            "evidence_code": e.evidence_code,
            "evidence_type": e.evidence_type,
            "source": e.source,
            "description": e.description,
            "unit": e.unit,
            "quality_flag": e.quality_flag,
            "payload": e.payload,
            "captured_at_local": to_plant_local_iso(e.captured_at_utc, tz),
            "is_synthetic": e.is_synthetic,
        }
        for e in evidence
    ]
    data["energy_mv"] = [
        {
            "id": m.id,
            "mv_code": m.mv_code,
            "line_id": m.line_id,
            "asset_id": m.asset_id,
            "measure_type": m.measure_type,
            "est_kwh": m.est_kwh,
            "est_inr": m.est_inr,
            "baseline_kwh": m.baseline_kwh,
            "post_action_kwh": m.post_action_kwh,
            "measured_savings_kwh": m.measured_savings_kwh,
            "measured_savings_inr": m.measured_savings_inr,
            "quality_passed": m.quality_passed,
            "boundary_supported": m.boundary_supported,
            "status": m.status,
            "rejection_reason": m.rejection_reason,
            "methodology": m.methodology,
            "evaluated_at_local": to_plant_local_iso(m.evaluated_at_utc, tz),
        }
        for m in mvs
    ]
    data["workforce_candidates"] = [
        {
            "employee_id": w.employee_id,
            "employee_name": w.employee_name,
            "employee_role": w.employee_role,
            "eligible": w.eligible,
            "rank_score": w.rank_score,
            "est_ot_cost_inr": w.est_ot_cost_inr,
            "reasons": w.reasons,
            "excluded_reasons": w.excluded_reasons,
            "selected_for_action": w.selected_for_action,
        }
        for w in wf_evals
    ]
    data["alarms"] = [
        {
            "id": al.id,
            "sensor_id": al.sensor_id,
            "asset_id": al.asset_id,
            "rule_code": al.rule_code,
            "rule_name": al.rule_name,
            "severity": al.severity,
            "state": al.state,
            "threshold_expr": al.threshold_expr,
            "ack_by": al.ack_by,
            "ack_breached": al.ack_breached,
            "raised_at_local": to_plant_local_iso(al.raised_at_utc, tz),
        }
        for al in alarms
    ]
    data["affected_line_details"] = [
        {
            "id": l.id,
            "name": l.name,
            "status": l.status,
            "output_factor": l.output_factor,
            "units_per_hour_actual": l.units_per_hour_actual,
            "rated_uph": l.rated_uph,
            "current_kw": l.current_kw,
            "status_reason": l.status_reason,
        }
        for l in lines
    ]
    data["affected_orders"] = [
        {
            "id": o.id,
            "order_code": o.order_code,
            "line_id": o.line_id,
            "customer_name": o.customer_name,
            "product_name": o.product_name,
            "target_qty": o.target_qty,
            "completed_qty": o.completed_qty,
            "urgency_tier": o.urgency_tier,
            "due_local": to_plant_local_iso(o.due_utc, tz),
            "revenue_per_hour_inr": o.revenue_per_hour_inr,
        }
        for o in orders
    ]
    data["affected_asset_details"] = [
        {"id": a.id, "name": a.name, "asset_type": a.asset_type, "state": a.state, "owner_role": a.owner_role}
        for a in assets
    ]
    ledger_rows = db.scalars(
        select(CaseImpactEntry)
        .where(CaseImpactEntry.plant_id == c.plant_id, CaseImpactEntry.case_id == c.id)
        .order_by(CaseImpactEntry.measure_key)
    ).all()
    if not ledger_rows:
        ledger_rows = recalculate_case_impact_ledger(db, case=c)
    data["impact_ledger"] = serialize_case_impact_ledger(ledger_rows, tz, currency_code)
    return data
