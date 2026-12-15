"""30-day shadow-mode pilot report generator separating observed, estimated, shadow, and verified values."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    AgentExecutionRun,
    CaseImpactEntry,
    IncidentCase,
    ShadowDecision,
)
from app.services.compliance_service import SUPPORT_NOT_CERTIFY_NOTICE
from app.services.config_service import get_plant


def generate_30d_pilot_report(
    db: Session,
    *,
    plant_id: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a bounded 30-day pilot report without conflating shadow recommendations with verified savings."""
    plant = get_plant(db, plant_id)
    now = ensure_utc(now_utc or utcnow())
    since = now - timedelta(days=30)

    cases = db.scalars(
        select(IncidentCase).where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.is_synthetic.is_(plant.is_synthetic),
            IncidentCase.opened_at_utc >= since,
        )
    ).all()
    shadows = db.scalars(
        select(ShadowDecision).where(
            ShadowDecision.plant_id == plant_id,
            ShadowDecision.is_synthetic.is_(plant.is_synthetic),
            ShadowDecision.created_at_utc >= since,
        )
    ).all()
    impacts = db.scalars(
        select(CaseImpactEntry).where(
            CaseImpactEntry.plant_id == plant_id,
            CaseImpactEntry.is_synthetic.is_(plant.is_synthetic),
            CaseImpactEntry.recalculated_at_utc >= since,
        )
    ).all()
    runs = db.scalars(
        select(AgentExecutionRun).where(
            AgentExecutionRun.plant_id == plant_id,
            AgentExecutionRun.is_synthetic.is_(plant.is_synthetic),
            AgentExecutionRun.started_at_utc >= since,
        )
    ).all()

    matched_shadows = sum(1 for s in shadows if s.matched_human is True)
    resolved_shadows = sum(1 for s in shadows if s.human_decision is not None)
    by_stage: dict[str, float] = {"estimated": 0.0, "measured": 0.0, "verified": 0.0}
    seen_dc: set[str] = set()
    for item in impacts:
        dc = item.double_count_key or f"{item.case_id}:{item.measure_key}"
        if dc in seen_dc:
            continue
        seen_dc.add(dc)
        if item.value_stage in by_stage and item.financial_value is not None:
            by_stage[item.value_stage] += float(item.financial_value)

    fallback_runs = sum(1 for r in runs if (r.retry_or_fallback_outcome or "").startswith("fallback"))
    return {
        "plant_id": plant.id,
        "window_start_utc": since.isoformat(),
        "window_end_utc": now.isoformat(),
        "report_type": "shadow_pilot_30d",
        "is_synthetic": plant.is_synthetic,
        "support_statement": SUPPORT_NOT_CERTIFY_NOTICE,
        "observed_outcomes": {
            "cases_opened": len(cases),
            "cases_closed": sum(1 for c in cases if c.status == "Closed"),
            "agent_runs_total": len(runs),
            "deterministic_fallback_runs": fallback_runs,
        },
        "shadow_recommendations": {
            "total": len(shadows),
            "resolved_with_human_comparison": resolved_shadows,
            "matched_human_decision": matched_shadows,
            "agreement_rate": round(matched_shadows / resolved_shadows, 3) if resolved_shadows else None,
            "safety_violations": sum(1 for s in shadows if s.safety_violation),
        },
        "estimated_opportunities": {
            "currency_code": plant.currency_code,
            "financial_total": round(by_stage["estimated"], 2),
        },
        "verified_results": {
            "currency_code": plant.currency_code,
            "measured_total": round(by_stage["measured"], 2),
            "verified_total": round(by_stage["verified"], 2),
        },
    }
