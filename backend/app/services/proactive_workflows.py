"""Advisory-locked proactive operational workflows (Daily Brief, Weekly Plan, Compliance Calendar)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    Certification,
    ComplianceRule,
    Employee,
    IncidentCase,
    PermitToWorkStatus,
    Plant,
    ProactiveBrief,
    TariffSchedule,
    WorkAction,
)
from app.services.agents.workforce_agent import compute_absence_risk_baseline
from app.services.recovery_coordinator import _acquire_xact_lock

_PROACTIVE_LOCK_NS = "proactive_workflows"


def generate_daily_brief(
    db: Session,
    *,
    plant: Plant,
    now_utc: datetime,
) -> ProactiveBrief:
    """Build or return today's plant-local Daily Brief strictly from stored evidence."""
    _acquire_xact_lock(db, _PROACTIVE_LOCK_NS, f"daily:{plant.id}")
    local_now = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone))
    period_key = local_now.date().isoformat()
    existing = db.scalar(
        select(ProactiveBrief).where(
            ProactiveBrief.plant_id == plant.id,
            ProactiveBrief.brief_type == "daily_brief",
            ProactiveBrief.period_key == period_key,
        )
    )
    if existing is not None:
        return existing

    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant.id)).all()
    open_maint = db.scalars(
        select(WorkAction)
        .join(IncidentCase, IncidentCase.id == WorkAction.case_id)
        .where(
            IncidentCase.plant_id == plant.id,
            WorkAction.action_kind == "ut_restore",
            WorkAction.status.in_(("Assigned", "In Progress", "Pending Approval")),
            WorkAction.is_synthetic.is_(plant.is_synthetic),
        )
        .limit(20)
    ).all()
    horizon_end = ensure_utc(now_utc) + timedelta(days=7)
    expiring_permits = db.scalars(
        select(PermitToWorkStatus).where(
            PermitToWorkStatus.plant_id == plant.id,
            PermitToWorkStatus.is_synthetic.is_(plant.is_synthetic),
            PermitToWorkStatus.expires_at_utc.is_not(None),
            PermitToWorkStatus.expires_at_utc <= horizon_end,
        ).limit(25)
    ).all()
    expiring_certs = db.execute(
        select(Certification.employee_id, Certification.skill_name, Certification.expires_on)
        .join(Employee, Employee.id == Certification.employee_id)
        .where(Employee.plant_id == plant.id, Employee.is_synthetic.is_(plant.is_synthetic))
        .limit(50)
    ).all()
    due_certs = [
        {"person_id": emp_id, "skill": skill, "expires_on": exp}
        for emp_id, skill, exp in expiring_certs
        if exp and exp <= (local_now.date() + timedelta(days=14)).isoformat()
    ]
    absence_baseline = compute_absence_risk_baseline(db, plant_id=plant.id, now_utc=now_utc)

    payload = {
        "period_key": period_key,
        "tariff_windows": [
            {"band": t.name, "from_hour": t.from_hour, "to_hour": t.to_hour, "rate_per_kwh": t.rate_per_kwh}
            for t in tariffs
        ],
        "maintenance_windows": [
            {"action_code": a.action_code, "asset_id": a.asset_id, "status": a.status}
            for a in open_maint
        ],
        "staffing_risk": absence_baseline,
        "expiring_permits": [
            {"permit_id": p.id, "zone_id": p.zone_id, "expires_at_utc": p.expires_at_utc.isoformat() if p.expires_at_utc else None}
            for p in expiring_permits
        ],
        "expiring_certifications": due_certs,
    }
    summary = (
        f"Daily Brief {period_key} ({plant.id}, {plant.timezone}): "
        f"{len(tariffs)} tariff window(s), {len(open_maint)} queued maintenance action(s), "
        f"{len(expiring_permits)} expiring permit(s), {len(due_certs)} expiring certification(s)."
    )
    brief = ProactiveBrief(
        id=str(uuid.uuid4()),
        plant_id=plant.id,
        brief_type="daily_brief",
        period_key=period_key,
        timezone=plant.timezone,
        summary_text=summary,
        summary_source="deterministic_fallback",
        payload=payload,
        evidence_ids=[],
        is_synthetic=plant.is_synthetic,
        generated_at_utc=utcnow(),
    )
    db.add(brief)
    db.flush()
    return brief


def generate_weekly_plan(
    db: Session,
    *,
    plant: Plant,
    now_utc: datetime,
) -> ProactiveBrief:
    """Generate idempotent plant-local weekly maintenance & compliance calendar summary."""
    _acquire_xact_lock(db, _PROACTIVE_LOCK_NS, f"weekly:{plant.id}")
    local_now = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone))
    iso_year, iso_week, _ = local_now.isocalendar()
    period_key = f"{iso_year}-W{iso_week:02d}"
    existing = db.scalar(
        select(ProactiveBrief).where(
            ProactiveBrief.plant_id == plant.id,
            ProactiveBrief.brief_type == "weekly_plan",
            ProactiveBrief.period_key == period_key,
        )
    )
    if existing is not None:
        return existing

    rules = db.scalars(select(ComplianceRule).where(ComplianceRule.plant_id == plant.id)).all()
    reviewed = [r for r in rules if r.status == "reviewed"]
    drafts = [r for r in rules if r.status == "draft"]
    summary = (
        f"Weekly Plan {period_key} ({plant.id}): "
        f"{len(reviewed)} reviewed compliance rule(s) active, {len(drafts)} draft rule(s) pending review."
    )
    brief = ProactiveBrief(
        id=str(uuid.uuid4()),
        plant_id=plant.id,
        brief_type="weekly_plan",
        period_key=period_key,
        timezone=plant.timezone,
        summary_text=summary,
        summary_source="deterministic_fallback",
        payload={
            "period_key": period_key,
            "reviewed_rules": [
                {"rule_code": r.rule_code, "category": r.category, "source_ref": r.source_ref}
                for r in reviewed
            ],
            "unreviewed_rules": [
                {"rule_code": r.rule_code, "category": r.category, "status": r.status}
                for r in drafts
            ],
        },
        evidence_ids=[],
        is_synthetic=plant.is_synthetic,
        generated_at_utc=utcnow(),
    )
    db.add(brief)
    db.flush()
    return brief


def run_proactive_workflows_sweep(db: Session, *, now_utc: datetime | None = None) -> int:
    """Worker-safe advisory-locked sweep generating due daily briefs and weekly plans per plant."""
    now = ensure_utc(now_utc or utcnow())
    plants = db.scalars(select(Plant).order_by(Plant.id)).all()
    generated = 0
    for plant in plants:
        got_lock = db.scalar(
            text("SELECT pg_try_advisory_xact_lock(88421004, hashtext(:pid))"),
            {"pid": plant.id},
        )
        if not got_lock:
            continue
        db.execute(text("SELECT set_config('smartplant.plant_id', :pid, true)"), {"pid": plant.id})
        generate_daily_brief(db, plant=plant, now_utc=now)
        generate_weekly_plan(db, plant=plant, now_utc=now)
        generated += 1
    return generated
