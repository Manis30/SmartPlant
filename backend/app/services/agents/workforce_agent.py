from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    AssetSkillRequirement,
    Certification,
    SkillDefinition,
    Employee,
    EmployeeSkill,
    IncidentCase,
    ProductionLine,
    Shift,
    SourceEvent,
    Vendor,
    WorkforceAbsenceRecord,
    WorkforceAttritionRecord,
    WorkforceCandidateEval,
)
from app.services.config_service import MissingPlantConfiguration, get_num_config, get_plant, get_threshold_map


@dataclass
class CandidateResult:
    employee_id: str
    name: str
    role: str
    shift_id: str
    line_id: str | None
    eligible: bool
    kind: str  # on_shift, call_in_ot, ineligible
    score: float
    est_ot_cost: float
    reasons: list[str]
    excluded_reasons: list[str]
    requires_approval: bool
    restricted_action_type: str | None


def current_shift_for_time(db: Session, now_utc: datetime, plant_id: str = "PL-01") -> str:
    plant = get_plant(db, plant_id)
    h = ensure_utc(now_utc).astimezone(ZoneInfo(plant.timezone)).hour
    shifts = db.scalars(select(Shift).where(Shift.plant_id == plant_id)).all()
    for sh in shifts:
        if sh.start_hour < sh.end_hour:
            if sh.start_hour <= h < sh.end_hour:
                return sh.id
        else:
            if h >= sh.start_hour or h < sh.end_hour:
                return sh.id
    if not plant.is_synthetic:
        raise MissingPlantConfiguration(plant_id, "active_shift_schedule")
    return shifts[0].id if shifts else "SH-A"


def canonical_skill_code(value: str) -> str:
    compact = "".join(ch for ch in value.lower() if ch.isalnum())
    return "LOTO" if compact in {"loto", "lockouttagout"} else value.strip()


def asset_skill_requirement(db: Session, plant_id: str, asset_id: str) -> tuple[str, bool]:
    if get_plant(db, plant_id).is_synthetic:
        return skill_for_asset(asset_id), True
    requirement = db.execute(
        select(SkillDefinition.code, AssetSkillRequirement.requires_loto)
        .join(SkillDefinition, SkillDefinition.id == AssetSkillRequirement.skill_definition_id)
        .where(AssetSkillRequirement.plant_id == plant_id, AssetSkillRequirement.asset_id == asset_id,
               SkillDefinition.plant_id == plant_id)
    ).one_or_none()
    if requirement is None:
        raise MissingPlantConfiguration(plant_id, f"asset_skill_requirement:{asset_id}")
    return requirement.code, requirement.requires_loto


def _valid_certificate(cert: Certification, day: date) -> bool:
    try:
        expiry = cert.expires_on_date or date.fromisoformat(cert.expires_on)
    except (TypeError, ValueError):
        return False
    return expiry >= day


def _fresh_snapshot(value: datetime | None, now: datetime, limit: float) -> bool:
    return value is not None and 0 <= (now - ensure_utc(value)).total_seconds() <= limit


def skill_for_asset(asset_id: str) -> str:
    if asset_id.startswith("AC"):
        return "Compressor Maintenance"
    if asset_id.startswith("BL"):
        return "Boiler Ops"
    if asset_id.startswith("EL") or asset_id.endswith("-PNL"):
        return "Electrical"
    return "Mechanical"


def evaluate_workforce_candidates(
    db: Session,
    *,
    required_skill: str,
    target_shift: str,
    target_line_id: str | None = None,
    need_loto: bool = True,
    case_id: str | None = None,
    request_type: str = "MAINT_CREW_REQUIRED",
    persist: bool = True,
    plant_id: str = "PL-01",
) -> tuple[list[CandidateResult], list[CandidateResult]]:
    """
    Deterministic workforce candidate eligibility and explainable ranking.
    Applies skill, valid certification, availability, rest-hour (>=11h), and weekly OT cap (<=20h).
    """
    tmap = get_threshold_map(db, plant_id)
    plant = get_plant(db, plant_id)
    max_ot_week = get_num_config(tmap, "max_overtime_per_week", 20.0)
    ot_shift_len = get_num_config(tmap, "overtime_shift_length", 8.0)
    min_rest_h = get_num_config(tmap, "workforce_rest_hours", 11.0)
    ot_rate = plant.overtime_hourly_rate

    employee_filters = [
        Employee.plant_id == plant_id, Employee.is_active.is_(True),
        Employee.is_synthetic.is_(plant.is_synthetic),
    ]
    employees = db.scalars(select(Employee).where(*employee_filters)).all()
    now = utcnow()
    required_skill = canonical_skill_code(required_skill)
    required_certificates = {"LOTO"} if need_loto else set()
    roster_max_age = None
    ot_multiplier = 2.0
    score_weights = (15.0, 25.0, 5.0, 10.0, 0.7)
    if not plant.is_synthetic:
        roster_max_age = get_num_config(tmap, "workforce_roster_max_age_seconds", 0)
        definition = db.scalar(select(SkillDefinition).where(
            SkillDefinition.plant_id == plant_id, SkillDefinition.code == required_skill,
        ))
        if definition is None:
            raise MissingPlantConfiguration(plant_id, f"skill_definition:{required_skill}")
        if definition.requires_certification:
            required_certificates.add(required_skill)
        ot_multiplier = get_num_config(tmap, "workforce_overtime_multiplier", 0)
        score_weights = (
            get_num_config(tmap, "workforce_score_skill", 0),
            get_num_config(tmap, "workforce_score_on_shift", 0),
            get_num_config(tmap, "workforce_score_call_in", 0),
            get_num_config(tmap, "workforce_score_same_line", 0),
            get_num_config(tmap, "workforce_score_overtime_penalty", 0),
        )
    local_day = now.astimezone(ZoneInfo(plant.timezone)).date()
    emp_ids = [e.id for e in employees]
    skills_rows = db.scalars(select(EmployeeSkill).where(EmployeeSkill.employee_id.in_(emp_ids))).all() if emp_ids else []
    cert_rows = db.scalars(select(Certification).where(Certification.employee_id.in_(emp_ids))).all() if emp_ids else []

    skills_by_emp: dict[str, dict[str, int]] = {}
    for sk in skills_rows:
        skills_by_emp.setdefault(sk.employee_id, {})[canonical_skill_code(sk.skill_name)] = sk.level

    certs_by_emp: dict[str, list[Certification]] = {}
    for c in cert_rows:
        certs_by_emp.setdefault(c.employee_id, []).append(c)

    eligible: list[CandidateResult] = []
    excluded: list[CandidateResult] = []

    for emp in employees:
        emp_skills = skills_by_emp.get(emp.id, {})
        emp_certs = certs_by_emp.get(emp.id, [])
        reasons: list[str] = []
        excl: list[str] = []

        if required_skill not in emp_skills:
            excl.append(f"Lacks required skill '{required_skill}'")
        if need_loto and "LOTO" not in emp_skills:
            excl.append("Lacks LOTO skill/authorisation")

        for code in {required_skill, *required_certificates}:
            matching = [c for c in emp_certs if canonical_skill_code(c.skill_code or c.skill_name) == code]
            if plant.is_synthetic:
                for cert in matching:
                    if cert.expired:
                        excl.append(f"Expired certification: {cert.cert_name} (expired {cert.expires_on})")
            elif code in required_certificates and not any(_valid_certificate(cert, local_day) for cert in matching):
                excl.append(f"No current certification for '{code}'")

        rest_hours: float | None = emp.hours_since_last_shift
        evidence_current = True
        if roster_max_age is not None:
            evidence_current = _fresh_snapshot(emp.ot_week_as_of_utc, now, roster_max_age)
            if not evidence_current:
                excl.append("Missing or stale weekly overtime observation")
            if not _fresh_snapshot(emp.rest_hours_as_of_utc, now, roster_max_age):
                excl.append("Missing or stale rest observation")
                rest_hours = None
            elif emp.last_shift_end_utc is not None:
                rest_hours = (now - ensure_utc(emp.last_shift_end_utc)).total_seconds() / 3600
            elif rest_hours is None or not math.isfinite(rest_hours):
                excl.append("Missing or invalid rest observation")
                rest_hours = None
            if emp.ot_week_hours is None or not math.isfinite(emp.ot_week_hours) or not 0 <= emp.ot_week_hours <= 168:
                excl.append("Missing or invalid weekly overtime total")
                evidence_current = False
        if rest_hours is not None and rest_hours < min_rest_h:
            excl.append(f"Rest-hour rule violation: {rest_hours:.1f}h < {min_rest_h:.0f}h minimum")

        if emp.on_leave:
            excl.append("On approved leave")
        if emp.absent:
            excl.append("Marked absent today")
        if emp.assigned_case_id and emp.assigned_case_id != case_id:
            excl.append(f"Already assigned to case {emp.assigned_case_id}")
        is_on_target_shift = emp.shift_id == target_shift and not emp.weekly_off
        if not is_on_target_shift:
            if emp.weekly_off and evidence_current:
                if emp.ot_week_hours + ot_shift_len > max_ot_week:
                    excl.append(
                        f"Overtime cap exceeded on weekly-off call-in: {emp.ot_week_hours:.0f}h + {ot_shift_len:.0f}h > {max_ot_week:.0f}h"
                    )
                else:
                    reasons.append(f"Weekly-off call-in eligible ({emp.ot_week_hours:.0f}h/{max_ot_week:.0f}h OT; requires OT approval)")
            else:
                excl.append(f"Scheduled on {emp.shift_id} (outside target shift {target_shift})")
        else:
            reasons.append(f"On-shift ({target_shift}) and available")

        if not excl:
            lvl = emp_skills.get(required_skill, 1)
            reasons.append(f"Skill '{required_skill}' level {lvl}")
            if need_loto:
                reasons.append("Valid LOTO authorisation")
            kind = "on_shift" if is_on_target_shift else "call_in_ot"
            requires_approval = kind == "call_in_ot" or (target_line_id is not None and emp.line_id != target_line_id)
            restricted_type = "overtime" if kind == "call_in_ot" else "reassignment" if requires_approval else None
            ot_cost = round(ot_shift_len * ot_rate * ot_multiplier, 0) if kind == "call_in_ot" else 0.0
            skill_weight, on_shift_weight, call_in_weight, same_line_weight, ot_penalty = score_weights
            score = round(
                lvl * skill_weight + (on_shift_weight if is_on_target_shift else call_in_weight)
                + (same_line_weight if emp.line_id == target_line_id else 0.0) - emp.ot_week_hours * ot_penalty,
                1,
            )
            eligible.append(
                CandidateResult(
                    employee_id=emp.id,
                    name=emp.name,
                    role=emp.role,
                    shift_id=emp.shift_id,
                    line_id=emp.line_id,
                    eligible=True,
                    kind=kind,
                    score=score,
                    est_ot_cost=ot_cost,
                    reasons=reasons,
                    excluded_reasons=[],
                    requires_approval=requires_approval,
                    restricted_action_type=restricted_type,
                )
            )
        else:
            # Store meaningful exclusions (skip employees who only lack the skill unless they are in maintenance/utilities)
            if not plant.is_synthetic or required_skill in emp_skills or emp.department in {"Maintenance", "Utilities"}:
                excluded.append(
                    CandidateResult(
                        employee_id=emp.id,
                        name=emp.name,
                        role=emp.role,
                        shift_id=emp.shift_id,
                        line_id=emp.line_id,
                        eligible=False,
                        kind="ineligible",
                        score=0.0,
                        est_ot_cost=0.0,
                        reasons=[],
                        excluded_reasons=excl,
                        requires_approval=False,
                        restricted_action_type=None,
                    )
                )


    eligible.sort(key=lambda c: c.score, reverse=True)

    if persist:
        for idx, cand in enumerate(eligible[:10]):
            db.add(
                WorkforceCandidateEval(
                    id=str(uuid.uuid4()),
                    case_id=case_id,
                    request_type=request_type,
                    required_skill=required_skill,
                    target_shift=target_shift,
                    target_line_id=target_line_id,
                    employee_id=cand.employee_id,
                    employee_name=cand.name,
                    employee_role=cand.role,
                    eligible=True,
                    rank_score=cand.score,
                    est_ot_cost=cand.est_ot_cost,
                    reasons=cand.reasons,
                    excluded_reasons=[],
                    selected_for_action=(idx == 0),
                )
            )
        for cand in excluded[:15]:
            db.add(
                WorkforceCandidateEval(
                    id=str(uuid.uuid4()),
                    case_id=case_id,
                    request_type=request_type,
                    required_skill=required_skill,
                    target_shift=target_shift,
                    target_line_id=target_line_id,
                    employee_id=cand.employee_id,
                    employee_name=cand.name,
                    employee_role=cand.role,
                    eligible=False,
                    rank_score=0.0,
                    est_ot_cost=0.0,
                    reasons=[],
                    excluded_reasons=cand.excluded_reasons,
                    selected_for_action=False,
                )
            )

    return eligible, excluded


def _resolve_plant_window_utc(
    tz_name: str,
    start_date: date | None,
    end_date: date | None,
    default_now_utc: datetime | None = None,
) -> tuple[datetime, datetime, date, date]:
    """Convert inclusive plant-local dates into [start_utc, end_utc_exclusive) bounds."""
    tz = ZoneInfo(tz_name)
    ref_utc = ensure_utc(default_now_utc or datetime.now(timezone.utc))
    ref_local_date = ref_utc.astimezone(tz).date()
    eff_end = end_date or ref_local_date
    eff_start = start_date or (eff_end - timedelta(days=365))
    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start
    start_local = datetime.combine(eff_start, time.min, tzinfo=tz)
    end_excl_local = datetime.combine(eff_end + timedelta(days=1), time.min, tzinfo=tz)
    return start_local.astimezone(timezone.utc), end_excl_local.astimezone(timezone.utc), eff_start, eff_end


def _format_bucket_label(bucket_dt: datetime, interval: Literal["day", "month", "year"]) -> str:
    if interval == "day":
        return bucket_dt.strftime("%Y-%m-%d")
    if interval == "month":
        return bucket_dt.strftime("%Y-%m")
    return bucket_dt.strftime("%Y")


def compute_workforce_analytics(
    db: Session,
    *,
    plant_id: str,
    start_date: date | None = None,
    end_date: date | None = None,
    interval: Literal["day", "month", "year"] = "month",
    shift_id: str | None = None,
    line_id: str | None = None,
    vendor_id: str | None = None,
    employment_type: Literal["direct", "contractor"] | None = None,
    page: int = 1,
    page_size: int = 25,
    reference_now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Compute plant-scoped workforce analytics using PostgreSQL SQL aggregation,
    plant-local timezone boundaries, explicit attrition denominators, and stable pagination.
    """
    plant = get_plant(db, plant_id)
    if not plant.is_synthetic and not plant.employee_analytics_enabled:
        return {"status": "disabled", "reason": "Employee analytics is disabled for this live plant by privacy policy.", "plant_id": plant_id, "items": []}
    tmap = get_threshold_map(db, plant_id)
    default_min_per_line = int(round(get_num_config(tmap, "min_operators_per_line", 4.0)))
    start_utc, end_excl_utc, eff_start_date, eff_end_date = _resolve_plant_window_utc(
        plant.timezone, start_date, end_date, reference_now_utc
    )

    # 1. Active employee counts (SQL aggregation)
    emp_filters = [Employee.plant_id == plant_id, Employee.is_active.is_(True)]
    if not plant.is_synthetic:
        emp_filters.append(Employee.is_synthetic.is_(False))
    if shift_id:
        emp_filters.append(Employee.shift_id == shift_id)
    if line_id:
        emp_filters.append(Employee.line_id == line_id)
    if vendor_id:
        emp_filters.append(Employee.vendor_id == vendor_id)
    if employment_type:
        emp_filters.append(Employee.employment_type == employment_type)

    emp_counts_row = db.execute(
        select(
            func.count(Employee.id).label("total"),
            func.coalesce(func.sum(case((Employee.employment_type == "direct", 1), else_=0)), 0).label("direct"),
            func.coalesce(func.sum(case((Employee.employment_type == "contractor", 1), else_=0)), 0).label("contractor"),
            func.coalesce(func.sum(case((Employee.absent.is_(True), 1), else_=0)), 0).label("marked_absent"),
            func.coalesce(func.sum(case((Employee.on_leave.is_(True), 1), else_=0)), 0).label("on_leave"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                Employee.absent.is_(False),
                                Employee.on_leave.is_(False),
                                Employee.weekly_off.is_(False),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("available_now"),
            func.coalesce(func.sum(case((Employee.gender.is_not(None), 1), else_=0)), 0).label("gender_populated"),
            func.coalesce(func.sum(case((func.lower(Employee.gender) == "male", 1), else_=0)), 0).label("gender_male"),
            func.coalesce(func.sum(case((func.lower(Employee.gender) == "female", 1), else_=0)), 0).label("gender_female"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            or_(
                                Employee.gender.is_(None),
                                ~func.lower(Employee.gender).in_(["male", "female"]),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("gender_unknown"),
        ).where(*emp_filters)
    ).one()

    total_employees = int(emp_counts_row.total or 0)
    direct_employees = int(emp_counts_row.direct or 0)
    contractor_employees = int(emp_counts_row.contractor or 0)
    demographics_available = bool(plant.workforce_demographics_approved) and int(emp_counts_row.gender_populated or 0) > 0
    if demographics_available:
        gender_breakdown: dict[str, Any] = {
            "status": "available",
            "male": int(emp_counts_row.gender_male or 0),
            "female": int(emp_counts_row.gender_female or 0),
            "unknown": int(emp_counts_row.gender_unknown or 0),
            "aggregate_only": True,
            "is_synthetic": plant.is_synthetic,
            "reason": "Aggregate demographic counts only; gender is never exposed per employee or used in staffing eligibility, ranking, or recommendations.",
        }
    else:
        gender_breakdown = {
            "status": "unavailable",
            "male": None,
            "female": None,
            "unknown": None,
            "aggregate_only": True,
            "is_synthetic": plant.is_synthetic,
            "reason": (
                "Demographic reporting is not approved for this plant."
                if not plant.workforce_demographics_approved
                else "No approved employee gender records exist for the selected filters."
            ),
        }

    # 2. Absence SQL filters & aggregations
    abs_filters = [
        WorkforceAbsenceRecord.plant_id == plant_id,
        WorkforceAbsenceRecord.absence_date_utc >= start_utc,
        WorkforceAbsenceRecord.absence_date_utc < end_excl_utc,
    ]
    if not plant.is_synthetic:
        abs_filters.append(WorkforceAbsenceRecord.is_synthetic.is_(False))
    if shift_id:
        abs_filters.append(WorkforceAbsenceRecord.shift_id == shift_id)
    if line_id:
        abs_filters.append(WorkforceAbsenceRecord.line_id == line_id)
    if vendor_id:
        abs_filters.append(WorkforceAbsenceRecord.vendor_id == vendor_id)
    if employment_type:
        abs_filters.append(WorkforceAbsenceRecord.employment_type == employment_type)

    abs_totals_row = db.execute(
        select(
            func.count(WorkforceAbsenceRecord.id).label("total"),
            func.coalesce(func.sum(case((WorkforceAbsenceRecord.planned.is_(True), 1), else_=0)), 0).label("planned"),
            func.coalesce(func.sum(case((WorkforceAbsenceRecord.planned.is_(False), 1), else_=0)), 0).label("unplanned"),
        ).where(*abs_filters)
    ).one()

    total_abs = int(abs_totals_row.total or 0)
    planned_abs = int(abs_totals_row.planned or 0)
    unplanned_abs = int(abs_totals_row.unplanned or 0)

    abs_cat_rows = db.execute(
        select(
            WorkforceAbsenceRecord.category,
            func.count(WorkforceAbsenceRecord.id).label("cnt"),
            func.coalesce(func.sum(case((WorkforceAbsenceRecord.planned.is_(False), 1), else_=0)), 0).label("unplanned_cnt"),
        )
        .where(*abs_filters)
        .group_by(WorkforceAbsenceRecord.category)
        .order_by(func.count(WorkforceAbsenceRecord.id).desc(), WorkforceAbsenceRecord.category.asc())
    ).all()

    abs_bucket_subq = (
        select(
            func.date_trunc(
                interval,
                func.timezone(plant.timezone, WorkforceAbsenceRecord.absence_date_utc),
            ).label("bucket"),
            WorkforceAbsenceRecord.planned.label("planned"),
        )
        .where(*abs_filters)
        .subquery()
    )
    abs_trend_rows = db.execute(
        select(
            abs_bucket_subq.c.bucket,
            func.count().label("total"),
            func.coalesce(func.sum(case((abs_bucket_subq.c.planned.is_(True), 1), else_=0)), 0).label("planned"),
            func.coalesce(func.sum(case((abs_bucket_subq.c.planned.is_(False), 1), else_=0)), 0).label("unplanned"),
        )
        .group_by(abs_bucket_subq.c.bucket)
        .order_by(abs_bucket_subq.c.bucket.asc())
    ).all()

    # 3. Attrition SQL filters & aggregations
    attr_filters = [
        WorkforceAttritionRecord.plant_id == plant_id,
        WorkforceAttritionRecord.separation_date_utc >= start_utc,
        WorkforceAttritionRecord.separation_date_utc < end_excl_utc,
    ]
    if not plant.is_synthetic:
        attr_filters.append(WorkforceAttritionRecord.is_synthetic.is_(False))
    if shift_id:
        attr_filters.append(WorkforceAttritionRecord.shift_id == shift_id)
    if line_id:
        attr_filters.append(WorkforceAttritionRecord.line_id == line_id)
    if vendor_id:
        attr_filters.append(WorkforceAttritionRecord.vendor_id == vendor_id)
    if employment_type:
        attr_filters.append(WorkforceAttritionRecord.employment_type == employment_type)

    attr_totals_row = db.execute(
        select(
            func.count(WorkforceAttritionRecord.id).label("total"),
            func.coalesce(func.sum(case((WorkforceAttritionRecord.voluntary.is_(True), 1), else_=0)), 0).label("voluntary"),
            func.coalesce(func.sum(case((WorkforceAttritionRecord.voluntary.is_(False), 1), else_=0)), 0).label("involuntary"),
        ).where(*attr_filters)
    ).one()
    total_attr = int(attr_totals_row.total or 0)
    voluntary_attr = int(attr_totals_row.voluntary or 0)
    involuntary_attr = int(attr_totals_row.involuntary or 0)

    attr_cat_rows = db.execute(
        select(
            WorkforceAttritionRecord.category,
            func.count(WorkforceAttritionRecord.id).label("cnt"),
        )
        .where(*attr_filters)
        .group_by(WorkforceAttritionRecord.category)
        .order_by(func.count(WorkforceAttritionRecord.id).desc(), WorkforceAttritionRecord.category.asc())
    ).all()

    attr_bucket_subq = (
        select(
            func.date_trunc(
                interval,
                func.timezone(plant.timezone, WorkforceAttritionRecord.separation_date_utc),
            ).label("bucket"),
            WorkforceAttritionRecord.voluntary.label("voluntary"),
        )
        .where(*attr_filters)
        .subquery()
    )
    attr_trend_rows = db.execute(
        select(
            attr_bucket_subq.c.bucket,
            func.count().label("total"),
            func.coalesce(func.sum(case((attr_bucket_subq.c.voluntary.is_(True), 1), else_=0)), 0).label("voluntary"),
            func.coalesce(func.sum(case((attr_bucket_subq.c.voluntary.is_(False), 1), else_=0)), 0).label("involuntary"),
        )
        .group_by(attr_bucket_subq.c.bucket)
        .order_by(attr_bucket_subq.c.bucket.asc())
    ).all()

    # Attrition rate denominator: average matched headcount across window start & window end
    base_dim_filters = [Employee.plant_id == plant_id]
    if not plant.is_synthetic:
        base_dim_filters.append(Employee.is_synthetic.is_(False))
    if shift_id:
        base_dim_filters.append(Employee.shift_id == shift_id)
    if line_id:
        base_dim_filters.append(Employee.line_id == line_id)
    if vendor_id:
        base_dim_filters.append(Employee.vendor_id == vendor_id)
    if employment_type:
        base_dim_filters.append(Employee.employment_type == employment_type)

    attr_origin_filter = [] if plant.is_synthetic else [WorkforceAttritionRecord.is_synthetic.is_(False)]
    sep_after_start_subq = (
        select(WorkforceAttritionRecord.employee_id)
        .where(
            WorkforceAttritionRecord.plant_id == plant_id,
            WorkforceAttritionRecord.separation_date_utc >= start_utc,
            *attr_origin_filter,
        )
        .subquery()
    )
    sep_after_end_subq = (
        select(WorkforceAttritionRecord.employee_id)
        .where(
            WorkforceAttritionRecord.plant_id == plant_id,
            WorkforceAttritionRecord.separation_date_utc >= end_excl_utc,
            *attr_origin_filter,
        )
        .subquery()
    )
    start_headcount = int(
        db.scalar(
            select(func.count(Employee.id)).where(
                *base_dim_filters,
                or_(Employee.hire_date.is_(None), Employee.hire_date <= eff_start_date),
                or_(Employee.is_active.is_(True), Employee.id.in_(select(sep_after_start_subq.c.employee_id))),
            )
        )
        or 0
    )
    end_headcount = int(
        db.scalar(
            select(func.count(Employee.id)).where(
                *base_dim_filters,
                or_(Employee.hire_date.is_(None), Employee.hire_date <= eff_end_date),
                or_(Employee.is_active.is_(True), Employee.id.in_(select(sep_after_end_subq.c.employee_id))),
            )
        )
        or 0
    )
    avg_headcount = round((start_headcount + end_headcount) / 2.0, 2)
    attrition_rate_pct = round((total_attr / avg_headcount) * 100.0, 2) if avg_headcount > 0 else None

    # 4. Vendor metrics (SQL aggregation)
    v_filters = [Vendor.plant_id == plant_id]
    if not plant.is_synthetic:
        v_filters.append(Vendor.is_synthetic.is_(False))
    if vendor_id:
        v_filters.append(Vendor.id == vendor_id)
    vendors = db.scalars(select(Vendor).where(*v_filters).order_by(Vendor.id.asc())).all()

    emp_by_vendor = {
        row.vendor_id: int(row.cnt)
        for row in db.execute(
            select(Employee.vendor_id, func.count(Employee.id).label("cnt"))
            .where(*emp_filters, Employee.vendor_id.is_not(None))
            .group_by(Employee.vendor_id)
        ).all()
    }
    abs_by_vendor = {
        row.vendor_id: int(row.cnt)
        for row in db.execute(
            select(WorkforceAbsenceRecord.vendor_id, func.count(WorkforceAbsenceRecord.id).label("cnt"))
            .where(*abs_filters, WorkforceAbsenceRecord.vendor_id.is_not(None))
            .group_by(WorkforceAbsenceRecord.vendor_id)
        ).all()
    }
    attr_by_vendor = {
        row.vendor_id: int(row.cnt)
        for row in db.execute(
            select(WorkforceAttritionRecord.vendor_id, func.count(WorkforceAttritionRecord.id).label("cnt"))
            .where(*attr_filters, WorkforceAttritionRecord.vendor_id.is_not(None))
            .group_by(WorkforceAttritionRecord.vendor_id)
        ).all()
    }

    vendor_items: list[dict[str, Any]] = []
    for v in vendors:
        headcount = emp_by_vendor.get(v.id, 0)
        cap = max(0, int(v.contract_headcount_cap or 0))
        vendor_items.append(
            {
                "vendor_id": v.id,
                "vendor_code": v.vendor_code,
                "name": v.name,
                "specialty": v.specialty,
                "active": v.active,
                "active_employees": headcount,
                "contract_headcount_cap": cap,
                "utilization_pct": round((headcount / cap) * 100.0, 1) if cap > 0 else None,
                "remaining_capacity": max(0, cap - headcount),
                "absences_in_window": abs_by_vendor.get(v.id, 0),
                "attritions_in_window": attr_by_vendor.get(v.id, 0),
                "hourly_rate": v.hourly_rate,
                "currency_code": plant.currency_code,
                "sla_response_hours": v.sla_response_hours,
                "is_synthetic": v.is_synthetic,
            }
        )

    # 5. Staffing coverage & gaps by plant, shift, and line (SQL aggregation)
    shifts = db.scalars(select(Shift).where(Shift.plant_id == plant_id).order_by(Shift.id.asc())).all()
    lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id).order_by(ProductionLine.id.asc())).all()
    matched_lines = [ln for ln in lines if not line_id or ln.id == line_id]
    shift_target_total = sum(int(ln.required_crew or default_min_per_line) for ln in matched_lines)

    shift_agg = {
        row.shift_id: row
        for row in db.execute(
            select(
                Employee.shift_id,
                func.count(Employee.id).label("headcount"),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(Employee.absent.is_(False), Employee.on_leave.is_(False), Employee.weekly_off.is_(False)), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("available"),
                func.coalesce(func.sum(case((Employee.employment_type == "direct", 1), else_=0)), 0).label("direct"),
                func.coalesce(func.sum(case((Employee.employment_type == "contractor", 1), else_=0)), 0).label("contractor"),
            )
            .where(*emp_filters)
            .group_by(Employee.shift_id)
        ).all()
    }
    by_shift_coverage: list[dict[str, Any]] = []
    for sh in shifts:
        if shift_id and sh.id != shift_id:
            continue
        r = shift_agg.get(sh.id)
        hc = int(r.headcount) if r else 0
        avail = int(r.available) if r else 0
        gap = max(0, shift_target_total - avail)
        by_shift_coverage.append(
            {
                "shift_id": sh.id,
                "shift_name": sh.name,
                "headcount": hc,
                "available": avail,
                "direct": int(r.direct) if r else 0,
                "contractor": int(r.contractor) if r else 0,
                "target_available": shift_target_total,
                "gap": gap,
                "coverage_pct": round((avail / shift_target_total) * 100.0, 1) if shift_target_total > 0 else None,
            }
        )

    line_agg = {
        (row.line_id, row.shift_id): row
        for row in db.execute(
            select(
                Employee.line_id,
                Employee.shift_id,
                func.count(Employee.id).label("headcount"),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(Employee.absent.is_(False), Employee.on_leave.is_(False), Employee.weekly_off.is_(False)), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("available"),
                func.coalesce(func.sum(case((Employee.employment_type == "direct", 1), else_=0)), 0).label("direct"),
                func.coalesce(func.sum(case((Employee.employment_type == "contractor", 1), else_=0)), 0).label("contractor"),
            )
            .where(*emp_filters, Employee.line_id.is_not(None))
            .group_by(Employee.line_id, Employee.shift_id)
        ).all()
    }
    by_line_coverage = []
    for ln in lines:
        if line_id and ln.id != line_id:
            continue
        req_crew = int(ln.required_crew or default_min_per_line)
        for sh in shifts:
            if shift_id and sh.id != shift_id:
                continue
            r = line_agg.get((ln.id, sh.id))
            hc = int(r.headcount) if r else 0
            avail = int(r.available) if r else 0
            gap = max(0, req_crew - avail)
            by_line_coverage.append(
                {
                    "line_id": ln.id,
                    "line_name": ln.name,
                    "shift_id": sh.id,
                    "headcount": hc,
                    "available": avail,
                    "direct": int(r.direct) if r else 0,
                    "contractor": int(r.contractor) if r else 0,
                    "target_available": req_crew,
                    "gap": gap,
                    "status": "understaffed" if gap > 0 else "covered",
                }
            )

    plant_target = sum(int(s["target_available"]) for s in by_shift_coverage)
    plant_avail = int(emp_counts_row.available_now or 0)
    plant_gap = max(0, plant_target - plant_avail)

    # 6. Stable SQL pagination for filtered active operational employee list
    safe_page = max(1, page)
    safe_size = max(1, min(100, page_size))
    paged_rows = db.scalars(
        select(Employee)
        .where(*emp_filters)
        .order_by(Employee.id.asc())
        .offset((safe_page - 1) * safe_size)
        .limit(safe_size)
    ).all()
    vendor_filters = [Vendor.plant_id == plant_id]
    if not plant.is_synthetic:
        vendor_filters.append(Vendor.is_synthetic.is_(False))
    vendor_name_map = {v.id: v.name for v in db.scalars(select(Vendor).where(*vendor_filters)).all()}

    def origin_counts(model) -> dict[str, int]:
        counts = {"live": 0, "synthetic": 0}
        for is_synthetic, count in db.execute(
            select(model.is_synthetic, func.count()).where(model.plant_id == plant_id).group_by(model.is_synthetic)
        ).all():
            counts["synthetic" if is_synthetic else "live"] = int(count)
        return counts

    source_event_origins = {"live": 0, "synthetic": 0}
    for is_synthetic, count in db.execute(
        select(SourceEvent.is_synthetic, func.count()).where(
            SourceEvent.plant_id == plant_id,
            SourceEvent.source_domain == "workforce",
            SourceEvent.dedupe_status == "accepted",
        ).group_by(SourceEvent.is_synthetic)
    ).all():
        source_event_origins["synthetic" if is_synthetic else "live"] = int(count)

    # 7. Deterministic staffing risk summary
    risk_assessment = assess_workforce_staffing_risk(
        db,
        plant_id=plant_id,
        now_utc=ensure_utc(reference_now_utc) if reference_now_utc else datetime.now(timezone.utc),
        shift_id=shift_id,
        line_id=line_id,
    )

    return {
        "plant_id": plant.id,
        "plant_name": plant.name,
        "timezone": plant.timezone,
        "currency_code": plant.currency_code,
        "currency_symbol": plant.currency_symbol,
        "is_synthetic": plant.is_synthetic,
        "data_provenance": {
            "employees": origin_counts(Employee),
            "vendors": origin_counts(Vendor),
            "absence_records": origin_counts(WorkforceAbsenceRecord),
            "attrition_records": origin_counts(WorkforceAttritionRecord),
            "accepted_workforce_events": source_event_origins,
        },
        "filters": {
            "start_date": eff_start_date.isoformat(),
            "end_date": eff_end_date.isoformat(),
            "window_start_utc": start_utc.isoformat(),
            "window_end_exclusive_utc": end_excl_utc.isoformat(),
            "interval": interval,
            "shift_id": shift_id,
            "line_id": line_id,
            "vendor_id": vendor_id,
            "employment_type": employment_type,
        },
        "headcount": {
            "total_employees": total_employees,
            "direct_employees": direct_employees,
            "contractor_employees": contractor_employees,
            "available_now": plant_avail,
            "on_leave": int(emp_counts_row.on_leave or 0),
            "marked_absent": int(emp_counts_row.marked_absent or 0),
        },
        "gender_breakdown": gender_breakdown,
        "vendor_summary": {
            "total_vendors": len(vendor_items),
            "total_vendor_workforce": contractor_employees,
            "vendors": vendor_items,
        },
        "absences": {
            "total_absences": total_abs,
            "planned_absences": planned_abs,
            "unplanned_absences": unplanned_abs,
            "unplanned_share_pct": round((unplanned_abs / total_abs) * 100.0, 1) if total_abs > 0 else None,
            "by_category": [
                {"category": r.category, "total": int(r.cnt), "unplanned": int(r.unplanned_cnt)}
                for r in abs_cat_rows
            ],
            "trend": [
                {
                    "period": _format_bucket_label(r.bucket, interval),
                    "total": int(r.total),
                    "planned": int(r.planned),
                    "unplanned": int(r.unplanned),
                }
                for r in abs_trend_rows
            ],
        },
        "attrition": {
            "total_separations": total_attr,
            "voluntary_separations": voluntary_attr,
            "involuntary_or_contract_end": involuntary_attr,
            "attrition_rate_pct": attrition_rate_pct,
            "numerator": total_attr,
            "denominator": avg_headcount,
            "start_headcount": start_headcount,
            "end_headcount": end_headcount,
            "calculation_method": (
                "(separations_in_window / average_headcount) * 100 "
                "where average_headcount = (matched_headcount_at_window_start + matched_headcount_at_window_end) / 2"
            ),
            "by_category": [
                {"category": r.category, "count": int(r.cnt)}
                for r in attr_cat_rows
            ],
            "trend": [
                {
                    "period": _format_bucket_label(r.bucket, interval),
                    "total": int(r.total),
                    "voluntary": int(r.voluntary),
                    "involuntary_or_contract_end": int(r.involuntary),
                }
                for r in attr_trend_rows
            ],
        },
        "coverage": {
            "plant": {
                "active_employees": total_employees,
                "available_now": plant_avail,
                "target_available": plant_target,
                "gap": plant_gap,
                "coverage_pct": round((plant_avail / plant_target) * 100.0, 1) if plant_target > 0 else None,
                "default_min_operators_per_line": default_min_per_line,
            },
            "by_shift": by_shift_coverage,
            "by_line": by_line_coverage,
        },
        "staffing_risk": risk_assessment,
        "employees": {
            "items": [
                {
                    "id": e.id,
                    "name": e.name,
                    "role": e.role,
                    "department": e.department,
                    "shift_id": e.shift_id,
                    "line_id": e.line_id,
                    "employment_type": e.employment_type,
                    "vendor_id": e.vendor_id,
                    "vendor_name": vendor_name_map.get(e.vendor_id) if e.vendor_id else None,
                    "hire_date": e.hire_date.isoformat() if e.hire_date else None,
                    "ot_week_hours": e.ot_week_hours,
                    "hours_since_last_shift": e.hours_since_last_shift,
                    "weekly_off": e.weekly_off,
                    "on_leave": e.on_leave,
                    "absent": e.absent,
                    "is_synthetic": e.is_synthetic,
                }
                for e in paged_rows
            ],
            "pagination": {
                "page": safe_page,
                "page_size": safe_size,
                "total": total_employees,
                "total_pages": max(1, math.ceil(total_employees / safe_size)) if total_employees > 0 else 1,
                "order_by": "id ASC",
            },
        },
        "integration_notice": "Roster, vendor, and workforce event records may have mixed provenance. Inspect data_provenance and per-record is_synthetic fields; customer-specific HRMS/VMS streaming and mapping still require site setup.",
    }


def assess_workforce_staffing_risk(
    db: Session,
    *,
    plant_id: str,
    now_utc: datetime,
    shift_id: str | None = None,
    line_id: str | None = None,
    required_skill: str | None = None,
    case_id: str | None = None,
) -> dict[str, Any]:
    """
    Deterministic Workforce Agent risk & option assessment using coverage gaps,
    recent unplanned absences, attrition history, and qualified internal/vendor supply.
    Never uses employee gender and never writes to HRMS or vendor systems.
    """
    plant = get_plant(db, plant_id)
    tmap = get_threshold_map(db, plant_id)
    employee_origin_filter = [] if plant.is_synthetic else [Employee.is_synthetic.is_(False)]
    vendor_origin_filter = [] if plant.is_synthetic else [Vendor.is_synthetic.is_(False)]
    absence_origin_filter = [] if plant.is_synthetic else [WorkforceAbsenceRecord.is_synthetic.is_(False)]
    attrition_origin_filter = [] if plant.is_synthetic else [WorkforceAttritionRecord.is_synthetic.is_(False)]
    default_min_per_line = int(round(get_num_config(tmap, "min_operators_per_line", 4.0)))
    ref_utc = ensure_utc(now_utc)
    target_shift = shift_id or current_shift_for_time(db, ref_utc, plant_id=plant_id)

    abs_30d_start = ref_utc - timedelta(days=30)
    attr_90d_start = ref_utc - timedelta(days=90)

    # Check active line coverage on target shift
    lines = db.scalars(
        select(ProductionLine).where(
            ProductionLine.plant_id == plant_id,
            *( [ProductionLine.id == line_id] if line_id else [] ),
        ).order_by(ProductionLine.id.asc())
    ).all()

    identified_gaps: list[dict[str, Any]] = []
    max_gap = 0
    for ln in lines:
        counts = db.execute(
            select(
                func.count(Employee.id).label("total"),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(Employee.absent.is_(False), Employee.on_leave.is_(False), Employee.weekly_off.is_(False)), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("available"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Employee.employment_type == "direct",
                                    Employee.absent.is_(False),
                                    Employee.on_leave.is_(False),
                                    Employee.weekly_off.is_(False),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("direct_avail"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Employee.employment_type == "contractor",
                                    Employee.absent.is_(False),
                                    Employee.on_leave.is_(False),
                                    Employee.weekly_off.is_(False),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("contractor_avail"),
            ).where(
                Employee.plant_id == plant_id,
                Employee.is_active.is_(True),
                Employee.shift_id == target_shift,
                Employee.line_id == ln.id,
                *employee_origin_filter,
            )
        ).one()
        avail = int(counts.available or 0)
        req_crew = int(ln.required_crew or default_min_per_line)
        gap = max(0, req_crew - avail)
        if gap > 0:
            max_gap = max(max_gap, gap)
            identified_gaps.append(
                {
                    "scope": "line_shift",
                    "shift_id": target_shift,
                    "line_id": ln.id,
                    "line_name": ln.name,
                    "available": avail,
                    "required": req_crew,
                    "gap": gap,
                    "direct_available": int(counts.direct_avail or 0),
                    "contractor_available": int(counts.contractor_avail or 0),
                }
            )

    unplanned_30d = int(
        db.scalar(
            select(func.count(WorkforceAbsenceRecord.id)).where(
                WorkforceAbsenceRecord.plant_id == plant_id,
                *absence_origin_filter,
                WorkforceAbsenceRecord.planned.is_(False),
                WorkforceAbsenceRecord.absence_date_utc >= abs_30d_start,
                WorkforceAbsenceRecord.absence_date_utc <= ref_utc,
                *( [WorkforceAbsenceRecord.shift_id == target_shift] if shift_id else [] ),
                *( [WorkforceAbsenceRecord.line_id == line_id] if line_id else [] ),
            )
        )
        or 0
    )
    attrition_90d = int(
        db.scalar(
            select(func.count(WorkforceAttritionRecord.id)).where(
                WorkforceAttritionRecord.plant_id == plant_id,
                *attrition_origin_filter,
                WorkforceAttritionRecord.separation_date_utc >= attr_90d_start,
                WorkforceAttritionRecord.separation_date_utc <= ref_utc,
                *( [WorkforceAttritionRecord.shift_id == target_shift] if shift_id else [] ),
                *( [WorkforceAttritionRecord.line_id == line_id] if line_id else [] ),
            )
        )
        or 0
    )

    # Check standby vendor headroom
    vendors = db.scalars(
        select(Vendor).where(Vendor.plant_id == plant_id, Vendor.active.is_(True), *vendor_origin_filter).order_by(Vendor.sla_response_hours.asc())
    ).all()
    active_by_vendor = {
        row.vendor_id: int(row.cnt)
        for row in db.execute(
            select(Employee.vendor_id, func.count(Employee.id).label("cnt"))
            .where(Employee.plant_id == plant_id, Employee.is_active.is_(True), Employee.vendor_id.is_not(None), *employee_origin_filter)
            .group_by(Employee.vendor_id)
        ).all()
    }
    vendor_headroom = [
        {
            "vendor_id": v.id,
            "name": v.name,
            "specialty": v.specialty,
            "current_headcount": active_by_vendor.get(v.id, 0),
            "cap": v.contract_headcount_cap,
            "available_slots": max(0, v.contract_headcount_cap - active_by_vendor.get(v.id, 0)),
            "sla_response_hours": v.sla_response_hours,
            "hourly_rate": v.hourly_rate,
            "is_synthetic": v.is_synthetic,
        }
        for v in vendors
        if (v.contract_headcount_cap - active_by_vendor.get(v.id, 0)) > 0
    ]

    # Deterministic risk score
    gap_points = sum(g["gap"] * 18 for g in identified_gaps)
    abs_points = min(25, unplanned_30d * 4)
    attr_points = min(25, attrition_90d * 6)
    risk_score = min(100, gap_points + abs_points + attr_points)
    risk_level = "high" if (risk_score >= 55 or max_gap >= 2) else "medium" if (risk_score >= 25 or identified_gaps) else "low"

    # Recommend qualified internal & vendor options (read-only/advisory; restricted actions require approval)
    target_ln = line_id or (identified_gaps[0]["line_id"] if identified_gaps else None)
    eff_skill = required_skill or ("Press Operation" if plant_id == "PL-02" else "CNC Operation")
    eligible_internal, excluded_internal = evaluate_workforce_candidates(
        db,
        required_skill=eff_skill,
        target_shift=target_shift,
        target_line_id=target_ln,
        need_loto=False,
        case_id=case_id,
        request_type="STAFFING_RISK_ASSESSMENT",
        persist=False,
        plant_id=plant_id,
    )

    options: list[dict[str, Any]] = []
    if eligible_internal:
        top = eligible_internal[0]
        options.append(
            {
                "option_type": "internal_candidate_coverage",
                "employee_id": top.employee_id,
                "employee_name": top.name,
                "kind": top.kind,
                "reason": "; ".join(top.reasons),
                "evidence": [f"Employee {top.employee_id} ({top.role}) on {top.shift_id}", f"Skill match: {eff_skill}"],
                "confidence": 0.9,
                "expected_benefit": f"Covers gap on {target_ln or target_shift} with est. overtime cost {plant.currency_symbol}{top.est_ot_cost:,.0f}",
                "constraints_and_risks": (
                    "Requires OT approval and rest-hour compliance"
                    if top.kind == "call_in_ot"
                    else "Cross-line reassignment leaves source workstation short if unbackfilled"
                ),
                "owner": "HR / Shift Planner",
                "approval_required": True,
                "restricted_action_type": top.restricted_action_type or "reassignment",
                "advisory_only": True,
            }
        )
    if vendor_headroom:
        top_v = vendor_headroom[0]
        options.append(
            {
                "option_type": "vendor_standby_dispatch",
                "vendor_id": top_v["vendor_id"],
                "vendor_name": top_v["name"],
                "specialty": top_v["specialty"],
                "reason": (
                    f"{top_v['name']} has {top_v['available_slots']} open contract slots "
                    f"({top_v['current_headcount']}/{top_v['cap']}) and {top_v['sla_response_hours']}h SLA."
                ),
                "evidence": [
                    f"Vendor {top_v['vendor_id']} rate {plant.currency_symbol}{top_v['hourly_rate']:.0f}/hr",
                    f"30d unplanned absences: {unplanned_30d}; 90d separations: {attrition_90d}",
                ],
                "confidence": 0.82,
                "expected_benefit": f"Restores shift capacity within {top_v['sla_response_hours']}h without exceeding direct-staff OT caps.",
                "constraints_and_risks": "Requires Plant Manager & Shift Planner approval; external vendor portal dispatch is outside SmartPlant scope.",
                "owner": "Plant Manager",
                "approval_required": True,
                "restricted_action_type": "vendor_dispatch",
                "advisory_only": True,
            }
        )

    return {
        "plant_id": plant_id,
        "evaluated_at_utc": ref_utc.isoformat(),
        "target_shift": target_shift,
        "risk_level": risk_level,
        "risk_score": risk_score,
        "evidence": [
            f"{len(identified_gaps)} line-shift slots below configured line crew target on {target_shift}",
            f"{unplanned_30d} unplanned absences recorded in trailing 30 days",
            f"{attrition_90d} separations recorded in trailing 90 days",
            f"{len(eligible_internal)} eligible internal candidates / {len(excluded_internal)} evaluated & excluded for '{eff_skill}'",
            f"{len(vendor_headroom)} active vendors with available contract capacity",
        ],
        "identified_gaps": identified_gaps,
        "metrics_window": {
            "unplanned_absences_30d": unplanned_30d,
            "separations_90d": attrition_90d,
            "eligible_internal_candidates": len(eligible_internal),
            "vendor_headroom_count": len(vendor_headroom),
        },
        "recommended_options": options,
        "advisory_note": "Deterministic Workforce Agent assessment only (gender excluded); overtime, reassignment, and vendor/roster changes require human approval and no HRMS/vendor writes occur.",
    }


def recalculate_affected_coverage(
    db: Session,
    *,
    plant_id: str,
    shift_ids: list[str],
    line_ids: list[str],
    observed_after: datetime | None = None,
    observed_before: datetime | None = None,
) -> dict[str, Any]:
    """Recalculate active crew coverage using SQL aggregation strictly for affected shifts and lines."""
    plant = get_plant(db, plant_id)
    employee_origin_filter = [] if plant.is_synthetic else [Employee.is_synthetic.is_(False)]
    if observed_after is not None and observed_before is not None:
        employee_origin_filter.extend([
            Employee.rest_hours_as_of_utc.between(observed_after, observed_before),
            Employee.ot_week_as_of_utc.between(observed_after, observed_before),
        ])
    tmap = get_threshold_map(db, plant_id)
    min_cov_pct = get_num_config(tmap, "min_line_coverage_pct", 100.0)
    default_min_line = int(round(get_num_config(tmap, "min_operators_per_line", 4.0)))
    clean_shifts = sorted({s for s in shift_ids if s})
    clean_lines = sorted({line_item for line_item in line_ids if line_item})

    if not clean_shifts or not clean_lines:
        return {
            "plant_id": plant_id,
            "affected_shift_ids": clean_shifts,
            "affected_line_ids": clean_lines,
            "affected_slots": [],
            "total_gap": 0,
            "max_shortfall": 0,
            "min_line_coverage_pct": min_cov_pct,
            "threshold_crossed": False,
        }

    lines = {
        ln.id: ln
        for ln in db.scalars(
            select(ProductionLine).where(
                ProductionLine.plant_id == plant_id,
                ProductionLine.id.in_(clean_lines),
            )
        ).all()
    }
    agg_rows = {
        (r.line_id, r.shift_id): r
        for r in db.execute(
            select(
                Employee.line_id,
                Employee.shift_id,
                func.count(Employee.id).label("headcount"),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(Employee.absent.is_(False), Employee.on_leave.is_(False), Employee.weekly_off.is_(False)), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("available"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Employee.employment_type == "direct",
                                    Employee.absent.is_(False),
                                    Employee.on_leave.is_(False),
                                    Employee.weekly_off.is_(False),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("direct_available"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Employee.employment_type == "contractor",
                                    Employee.absent.is_(False),
                                    Employee.on_leave.is_(False),
                                    Employee.weekly_off.is_(False),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("contractor_available"),
            )
            .where(
                Employee.plant_id == plant_id,
                Employee.is_active.is_(True),
                Employee.shift_id.in_(clean_shifts),
                Employee.line_id.in_(clean_lines),
                *employee_origin_filter,
            )
            .group_by(Employee.line_id, Employee.shift_id)
        ).all()
    }

    slots: list[dict[str, Any]] = []
    total_gap = 0
    max_shortfall = 0
    any_crossed = False
    for sh_id in clean_shifts:
        for ln_id in clean_lines:
            ln = lines.get(ln_id)
            if not ln:
                continue
            req = int(ln.required_crew or default_min_line)
            row = agg_rows.get((ln_id, sh_id))
            hc = int(row.headcount) if row else 0
            avail = int(row.available) if row else 0
            gap = max(0, req - avail)
            cov_pct = round((avail / req) * 100.0, 1) if req > 0 else 100.0
            crossed = gap > 0 and (cov_pct < min_cov_pct or min_cov_pct >= 100.0)
            if crossed:
                any_crossed = True
            total_gap += gap
            max_shortfall = max(max_shortfall, gap)
            slots.append(
                {
                    "shift_id": sh_id,
                    "line_id": ln_id,
                    "line_name": ln.name,
                    "headcount": hc,
                    "available": avail,
                    "direct_available": int(row.direct_available) if row else 0,
                    "contractor_available": int(row.contractor_available) if row else 0,
                    "required": req,
                    "gap": gap,
                    "coverage_pct": cov_pct,
                    "threshold_pct": min_cov_pct,
                    "threshold_crossed": crossed,
                }
            )

    return {
        "plant_id": plant_id,
        "affected_shift_ids": clean_shifts,
        "affected_line_ids": clean_lines,
        "affected_slots": slots,
        "total_gap": total_gap,
        "max_shortfall": max_shortfall,
        "min_line_coverage_pct": min_cov_pct,
        "threshold_crossed": any_crossed,
    }


def assess_vendor_capacity_impact(
    db: Session,
    *,
    plant_id: str,
    vendor: Vendor,
) -> dict[str, Any]:
    """Evaluate operational exposure from a vendor capacity/status change across only its deployed shifts & lines."""
    plant = get_plant(db, plant_id)
    employee_origin_filter = [] if plant.is_synthetic else [Employee.is_synthetic.is_(False)]
    tmap = get_threshold_map(db, plant_id)
    min_buffer = int(round(get_num_config(tmap, "vendor_buffer_min_slots", 2.0)))

    deployments = db.execute(
        select(
            Employee.shift_id,
            Employee.line_id,
            func.count(Employee.id).label("cnt"),
        )
        .where(
            Employee.plant_id == plant_id,
            Employee.is_active.is_(True),
            Employee.vendor_id == vendor.id,
            *employee_origin_filter,
        )
        .group_by(Employee.shift_id, Employee.line_id)
    ).all()

    active_contractors = sum(int(r.cnt) for r in deployments)
    affected_shifts = sorted({r.shift_id for r in deployments if r.shift_id})
    affected_lines = sorted({r.line_id for r in deployments if r.line_id})
    coverage = recalculate_affected_coverage(
        db,
        plant_id=plant_id,
        shift_ids=affected_shifts,
        line_ids=affected_lines,
    )

    cap = max(0, int(vendor.contract_headcount_cap or 0))
    remaining_slots = cap - active_contractors
    over_cap = active_contractors > cap
    buffer_breached = active_contractors > 0 and remaining_slots < min_buffer
    deactivated_with_crew = (not vendor.active) and active_contractors > 0
    threshold_crossed = bool(
        deactivated_with_crew
        or over_cap
        or buffer_breached
    )

    reasons: list[str] = []
    if deactivated_with_crew:
        reasons.append(f"Vendor '{vendor.name}' deactivated while {active_contractors} active contractors are deployed")
    if over_cap:
        reasons.append(f"Active vendor headcount ({active_contractors}) exceeds new contract cap ({cap})")
    elif buffer_breached:
        reasons.append(f"Remaining vendor buffer ({remaining_slots} slots) dropped below configured minimum ({min_buffer})")
    if coverage["threshold_crossed"]:
        reasons.append(f"Deployed line coverage dropped below {coverage['min_line_coverage_pct']}% (gap={coverage['total_gap']})")

    return {
        "vendor_id": vendor.id,
        "vendor_name": vendor.name,
        "specialty": vendor.specialty,
        "active": vendor.active,
        "contract_headcount_cap": cap,
        "active_contractors": active_contractors,
        "remaining_slots": remaining_slots,
        "min_buffer_threshold": min_buffer,
        "over_cap": over_cap,
        "buffer_breached": buffer_breached,
        "deactivated_with_crew": deactivated_with_crew,
        "affected_coverage": coverage,
        "threshold_crossed": threshold_crossed,
        "reasons": reasons,
    }


def verify_workforce_coverage_recovery(
    db: Session,
    *,
    case: IncidentCase,
    now_utc: datetime,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Deterministic Workforce verification: confirm affected shift/line coverage & vendor capacity meet thresholds."""
    plant = get_plant(db, case.plant_id)
    employee_origin_filter = [] if plant.is_synthetic else [Employee.is_synthetic.is_(False)]
    observed_before = ensure_utc(now_utc)
    observed_after = None
    if not plant.is_synthetic:
        max_age = get_num_config(get_threshold_map(db, plant.id), "workforce_roster_max_age_seconds", 0)
        observed_after = observed_before - timedelta(seconds=max_age)

    src_rows = db.scalars(
        select(SourceEvent).where(
            SourceEvent.case_id == case.id,
            SourceEvent.source_domain == "workforce",
            SourceEvent.dedupe_status == "accepted",
            *([] if case.is_synthetic else [SourceEvent.is_synthetic.is_(False)]),
        )
    ).all()

    emp_ids = sorted({s.employee_id for s in src_rows if s.employee_id})
    emps = (
        db.scalars(
            select(Employee).where(
                Employee.plant_id == case.plant_id,
                Employee.id.in_(emp_ids),
                *employee_origin_filter,
            )
        ).all()
        if emp_ids
        else []
    )
    shift_ids = sorted({e.shift_id for e in emps if e.shift_id})
    if not shift_ids:
        shift_ids = [current_shift_for_time(db, now_utc, plant_id=case.plant_id)]

    vendor_ids = sorted(
        {
            str(s.payload.get("vendor_id"))
            for s in src_rows
            if isinstance(s.payload, dict) and isinstance(s.payload.get("vendor_id"), str) and s.payload.get("vendor_id")
        }
    )

    checks: list[dict[str, Any]] = []
    all_ok = True
    reasons: list[str] = []

    if case.affected_lines:
        cov = recalculate_affected_coverage(
            db,
            plant_id=case.plant_id,
            shift_ids=shift_ids,
            line_ids=list(case.affected_lines),
            observed_after=observed_after, observed_before=observed_before,
        )
        if observed_after is not None and len(cov["affected_slots"]) < len(set(case.affected_lines)) * len(shift_ids):
            all_ok = False
            reasons.append("Live workforce coverage is missing for part of the affected scope.")
        for slot in cov["affected_slots"]:
            slot_ok = not slot["threshold_crossed"]
            if not slot_ok:
                all_ok = False
                reasons.append(
                    f"{slot['line_id']} ({slot['shift_id']}): {slot['available']}/{slot['required']} ({slot['coverage_pct']}% < {slot['threshold_pct']}%)"
                )
            checks.append(
                {
                    "name": f"Line {slot['line_id']} crew coverage ({slot['shift_id']})",
                    "ok": slot_ok,
                    "detail": f"{slot['available']}/{slot['required']} available ({slot['coverage_pct']}%; threshold {slot['threshold_pct']}%)",
                }
            )
    elif emps:
        # Shared/float department staffing verification
        for e in emps:
            dept_avail = int(
                db.scalar(
                    select(func.count(Employee.id)).where(
                        Employee.plant_id == case.plant_id,
                        Employee.is_active.is_(True),
                        Employee.shift_id == e.shift_id,
                        Employee.department == e.department,
                        Employee.absent.is_(False),
                        Employee.on_leave.is_(False),
                        Employee.weekly_off.is_(False),
                        *employee_origin_filter,
                        *([] if observed_after is None else [
                            Employee.rest_hours_as_of_utc.between(observed_after, observed_before),
                            Employee.ot_week_as_of_utc.between(observed_after, observed_before),
                        ]),
                    )
                )
                or 0
            )
            dept_ok = dept_avail >= 2
            if not dept_ok:
                all_ok = False
                reasons.append(f"{e.department} ({e.shift_id}) has only {dept_avail} available (< 2 required)")
            checks.append(
                {
                    "name": f"Department {e.department} shift redundancy ({e.shift_id})",
                    "ok": dept_ok,
                    "detail": f"{dept_avail} available specialists (minimum 2)",
                }
            )

    for vid in vendor_ids:
        v = db.get(Vendor, vid)
        if not v or v.plant_id != case.plant_id:
            continue
        v_imp = assess_vendor_capacity_impact(db, plant_id=case.plant_id, vendor=v)
        v_ok = not v_imp["threshold_crossed"]
        if not v_ok:
            all_ok = False
            reasons.extend(v_imp["reasons"])
        checks.append(
            {
                "name": f"Vendor capacity {v.vendor_code}",
                "ok": v_ok,
                "detail": (
                    f"active={v.active}, deployed={v_imp['active_contractors']}/{v.contract_headcount_cap}, "
                    f"remaining={v_imp['remaining_slots']} (min buffer {v_imp['min_buffer_threshold']})"
                ),
            }
        )

    if not checks:
        checks.append({"name": "Workforce staffing threshold", "ok": True, "detail": "No active staffing deficits linked to case."})

    expl = (
        "Staffing coverage and vendor capacity meet configured requirements."
        if all_ok
        else f"Staffing requirements remain unmet: {'; '.join(reasons)}."
    )
    return all_ok, checks, expl


def load_compliance_workforce_limits(
    db: Session,
    *,
    plant_id: str,
    now_utc: datetime,
) -> dict[str, Any]:
    """Load reviewed compliance limits for working hours, rest periods, and overtime without inventing legal values."""
    from app.services.compliance_service import SUPPORT_NOT_CERTIFY_NOTICE, get_active_reviewed_rule

    out: dict[str, Any] = {"support_statement": SUPPORT_NOT_CERTIFY_NOTICE, "rules": {}, "needs_review": []}
    for cat in ("working_hours", "rest_period", "overtime_cap"):
        rule, has_draft = get_active_reviewed_rule(db, plant_id=plant_id, category=cat, now_utc=now_utc)
        if rule is not None:
            out["rules"][cat] = {
                "rule_code": rule.rule_code,
                "parameters": rule.parameters,
                "source_ref": rule.source_ref,
                "status": rule.status,
            }
        elif has_draft:
            out["needs_review"].append(cat)
    return out


def compute_absence_risk_baseline(
    db: Session,
    *,
    plant_id: str,
    shift_id: str | None = None,
    lookback_days: int = 30,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Explainable rolling absence-rate baseline per shift/line using zero demographic features."""
    plant = get_plant(db, plant_id)
    now = ensure_utc(now_utc or utcnow())
    if not plant.is_synthetic and not plant.employee_analytics_enabled:
        return {
            "plant_id": plant_id,
            "supported": False,
            "reason": "employee_analytics_disabled_by_privacy_policy",
            "is_synthetic": plant.is_synthetic,
        }
    window_start = now - timedelta(days=max(7, min(90, lookback_days)))
    filters = [
        WorkforceAbsenceRecord.plant_id == plant_id,
        WorkforceAbsenceRecord.is_synthetic.is_(plant.is_synthetic),
        WorkforceAbsenceRecord.absence_date_utc >= window_start,
    ]
    if shift_id:
        filters.append(WorkforceAbsenceRecord.shift_id == shift_id)
    rows = db.scalars(select(WorkforceAbsenceRecord).where(*filters)).all()
    unplanned = sum(1 for r in rows if not r.planned)
    planned = len(rows) - unplanned
    active_count = int(
        db.scalar(
            select(func.count(Employee.id)).where(
                Employee.plant_id == plant_id,
                Employee.is_active.is_(True),
                Employee.is_synthetic.is_(plant.is_synthetic),
            )
        ) or 0
    )
    denom = max(1, active_count * max(1, lookback_days))
    rate_pct = round((unplanned / denom) * 100.0, 3)
    return {
        "plant_id": plant_id,
        "supported": True,
        "shift_id": shift_id,
        "lookback_days": lookback_days,
        "planned_absences": planned,
        "unplanned_absences": unplanned,
        "active_headcount": active_count,
        "unplanned_absence_rate_pct": rate_pct,
        "features_used": ["shift_id", "absence_date", "planned_flag", "active_headcount"],
        "demographics_excluded": True,
        "is_synthetic": plant.is_synthetic,
    }


def build_pseudonymous_handover_summary(
    db: Session,
    *,
    plant_id: str,
    from_shift: str,
    to_shift: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a pseudonymous shift-handover summary (employee IDs only; no names or demographics)."""
    plant = get_plant(db, plant_id)
    now = ensure_utc(now_utc or utcnow())
    if not plant.is_synthetic and not plant.employee_analytics_enabled:
        return {
            "plant_id": plant_id,
            "supported": False,
            "reason": "employee_analytics_disabled_by_privacy_policy",
            "is_synthetic": plant.is_synthetic,
        }
    open_cases = db.scalars(
        select(IncidentCase).where(
            IncidentCase.plant_id == plant_id,
            IncidentCase.status != "Closed",
            IncidentCase.is_synthetic.is_(plant.is_synthetic),
        ).order_by(desc(IncidentCase.priority_score)).limit(10)
    ).all()
    on_shift = db.scalars(
        select(Employee).where(
            Employee.plant_id == plant_id,
            Employee.shift_id == to_shift,
            Employee.is_active.is_(True),
            Employee.is_synthetic.is_(plant.is_synthetic),
        ).order_by(Employee.id).limit(20)
    ).all()
    pseudonymous_crew = [
        {
            "person_id": e.id,
            "line_id": e.line_id,
            "absent": e.absent,
            "on_leave": e.on_leave,
            "weekly_off": e.weekly_off,
            "ot_week_hours": e.ot_week_hours,
        }
        for e in on_shift
    ]
    deterministic_summary = (
        f"Handover {from_shift}->{to_shift} ({plant.id}): "
        f"{len(open_cases)} open cases, {len(pseudonymous_crew)} rostered crew IDs on target shift."
    )
    return {
        "plant_id": plant.id,
        "supported": True,
        "from_shift": from_shift,
        "to_shift": to_shift,
        "generated_at_utc": now.isoformat(),
        "open_case_codes": [c.case_code for c in open_cases],
        "pseudonymous_crew": pseudonymous_crew,
        "summary": deterministic_summary,
        "demographics_excluded": True,
        "is_synthetic": plant.is_synthetic,
    }

