from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import (
    Certification,
    Employee,
    EmployeeSkill,
    Shift,
    WorkforceCandidateEval,
)
from app.services.config_service import get_num_config, get_plant, get_threshold_map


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
    est_ot_cost_inr: float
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
    return "SH-A"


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
    max_ot_week = get_num_config(tmap, "max_overtime_per_week", 20.0)
    ot_shift_len = get_num_config(tmap, "overtime_shift_length", 8.0)
    min_rest_h = get_num_config(tmap, "workforce_rest_hours", 11.0)

    employees = db.scalars(select(Employee).where(Employee.plant_id == plant_id)).all()
    skills_rows = db.scalars(select(EmployeeSkill)).all()
    cert_rows = db.scalars(select(Certification)).all()

    skills_by_emp: dict[str, dict[str, int]] = {}
    for sk in skills_rows:
        skills_by_emp.setdefault(sk.employee_id, {})[sk.skill_name] = sk.level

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

        # Valid certification check
        for req_sk in ({required_skill, "LOTO"} if need_loto else {required_skill}):
            matching_certs = [c for c in emp_certs if c.skill_name == req_sk]
            for mc in matching_certs:
                if mc.expired:
                    excl.append(f"Expired certification: {mc.cert_name} (expired {mc.expires_on})")

        if emp.on_leave:
            excl.append("On approved leave")
        if emp.absent:
            excl.append("Marked absent today")
        if emp.assigned_case_id and emp.assigned_case_id != case_id:
            excl.append(f"Already assigned to case {emp.assigned_case_id}")
        if emp.hours_since_last_shift < min_rest_h:
            excl.append(
                f"Rest-hour rule violation: {emp.hours_since_last_shift:.1f}h < {min_rest_h:.0f}h minimum"
            )

        is_on_target_shift = emp.shift_id == target_shift and not emp.weekly_off
        if not is_on_target_shift:
            if emp.weekly_off:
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
            ot_cost = round(ot_shift_len * 380.0 * 2.0, 0) if kind == "call_in_ot" else 0.0
            score = round(
                lvl * 15.0
                + (25.0 if kind == "on_shift" else 5.0)
                + (10.0 if emp.line_id == target_line_id else 0.0)
                - emp.ot_week_hours * 0.7,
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
                    est_ot_cost_inr=ot_cost,
                    reasons=reasons,
                    excluded_reasons=[],
                    requires_approval=requires_approval,
                    restricted_action_type=restricted_type,
                )
            )
        else:
            # Store meaningful exclusions (skip employees who only lack the skill unless they are in maintenance/utilities)
            if required_skill in emp_skills or emp.department in {"Maintenance", "Utilities"}:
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
                        est_ot_cost_inr=0.0,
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
                    est_ot_cost_inr=cand.est_ot_cost_inr,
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
                    est_ot_cost_inr=0.0,
                    reasons=[],
                    excluded_reasons=cand.excluded_reasons,
                    selected_for_action=False,
                )
            )

    return eligible, excluded
