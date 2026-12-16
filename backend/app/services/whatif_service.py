"""Operational what-if scenario comparison using read-only CP-SAT solvers, checkers, and Safety Critic."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agentic.safety_critic import critique_option
from app.core.time_utils import ensure_utc, utcnow
from app.models import IncidentCase, Plant, ProductionLine, ProductionOrder, TariffSchedule, UtilityAsset, Vendor
from app.optimization.checker import check_load_schedule
from app.optimization.load_shift import FlexibleLoad, LoadShiftProblem, solve_load_shift
from app.optimization.maintenance import MaintenanceProblem, MaintenanceTask, Window, check_maintenance_schedule, solve_maintenance
from app.optimization.shift_cover import ShiftCoverProblem, StaffingCandidate, StaffingDemand, check_coverage, solve_shift_cover


class WhatIfOptionOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scenario_id: str
    case_reference: str
    plant_id: str
    is_synthetic: bool
    option_kind: Literal["energy_load_shift", "utilities_maintenance", "workforce_shift_cover", "cross_domain_baseline"]
    input_snapshot: dict[str, Any]
    assumptions: list[str]
    constraints: list[str]
    estimated_operational_impact: dict[str, Any]
    estimated_cost: float | None = None
    currency_code: str
    feasibility: Literal["optimal", "feasible", "infeasible", "timeout", "unavailable", "checker_rejected", "unknown"]
    independent_check: dict[str, Any]
    safety_critic: dict[str, Any]
    missing_information: list[str]
    uncertainty_and_limitations: list[str]
    modelled_estimate_only: Literal[True] = True
    can_execute_directly: Literal[False] = False


class WhatIfComparisonResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_id: str
    case_code: str
    plant_id: str
    is_synthetic: bool
    evaluated_at_utc: datetime
    alternatives: list[WhatIfOptionOutcome]
    modelled_estimate_only: Literal[True] = True
    can_execute_directly: Literal[False] = False


def run_case_whatif_comparison(
    db: Session,
    *,
    plant_id: str,
    case_id: str,
    now_utc: datetime | None = None,
    load_shift_problem: LoadShiftProblem | None = None,
    shift_cover_problem: ShiftCoverProblem | None = None,
    maintenance_problem: MaintenanceProblem | None = None,
) -> WhatIfComparisonResult:
    """Compare hypothetical recovery alternatives against constraints and Safety Critic without mutating live state."""
    now = ensure_utc(now_utc or utcnow())
    plant = db.get(Plant, plant_id)
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
    if plant is None or case is None:
        raise ValueError(f"Case '{case_id}' or plant '{plant_id}' not found.")

    alternatives: list[WhatIfOptionOutcome] = []
    tariffs = db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == plant_id)).all()
    assets = db.scalars(
        select(UtilityAsset).where(UtilityAsset.plant_id == plant_id, UtilityAsset.id.in_(case.affected_assets or [""]))
    ).all() if case.affected_assets else []
    lines = db.scalars(
        select(ProductionLine).where(ProductionLine.plant_id == plant_id, ProductionLine.id.in_(case.affected_lines or [""]))
    ).all() if case.affected_lines else []
    orders = db.scalars(
        select(ProductionOrder).where(ProductionOrder.plant_id == plant_id).limit(8)
    ).all()
    vendors = db.scalars(
        select(Vendor).where(Vendor.plant_id == plant_id, Vendor.active.is_(True)).limit(10)
    ).all()

    # 1. Energy load-shifting what-if (either operator-supplied problem or conservative 4-slot default when tariffs exist)
    ls_missing: list[str] = []
    if load_shift_problem is None:
        if not tariffs:
            ls_missing.append("plant_tariff_schedule_missing")
            ls_prob = LoadShiftProblem(
                loads=[FlexibleLoad(load_id="deferred-batch", power_watts=1000, duration_slots=1, release_slot=0, due_slot=4)],
                baseline_watts=[2000, 2000, 1000, 1000],
                tariff_milli_per_kwh=[8000, 8000, 4000, 4000],
                demand_cap_watts=3500,
                demand_charge_milli_per_kw=0,
                prior_billed_peak_watts=2000,
            )
        else:
            rates = [round(float(tariffs[i % len(tariffs)].rate_per_kwh) * 1000) for i in range(4)]
            ls_prob = LoadShiftProblem(
                loads=[FlexibleLoad(load_id=f"flex-{case.case_code}", power_watts=1000, duration_slots=1, release_slot=0, due_slot=4)],
                baseline_watts=[2000, 2000, 1500, 1500],
                tariff_milli_per_kwh=rates,
                demand_cap_watts=4000,
                demand_charge_milli_per_kw=0,
                prior_billed_peak_watts=2000,
            )
            ls_missing.append("default_hypothetical_load_profile_used")
    else:
        ls_prob = load_shift_problem

    ls_res = solve_load_shift(ls_prob)
    ls_chk = check_load_schedule(ls_prob, ls_res.assignments) if ls_res.assignments else None
    ls_critic = critique_option(
        db,
        case=case,
        recommendation={"domain": "energy", "restricted_action_type": "schedule_change", "approval_required": True, "evidence_ids": []},
        now_utc=now,
    )
    alternatives.append(
        WhatIfOptionOutcome(
            scenario_id=f"whatif-en-{uuid.uuid4().hex[:8]}",
            case_reference=case.case_code,
            plant_id=plant_id,
            is_synthetic=case.is_synthetic,
            option_kind="energy_load_shift",
            input_snapshot={"load_count": len(ls_prob.loads), "horizon_slots": len(ls_prob.baseline_watts)},
            assumptions=["Modelled 15-minute discrete slots; excludes unmodeled surge transients."],
            constraints=[f"demand_cap_watts={ls_prob.demand_cap_watts}", "critical_loads_fixed"],
            estimated_operational_impact={"assignments": [a.model_dump(mode="json") for a in ls_res.assignments], "order_count_checked": len(orders)},
            estimated_cost=round(float(ls_res.objective_numerator) / float(ls_res.objective_denominator), 2) if ls_res.objective_numerator is not None else None,
            currency_code=plant.currency_code,
            feasibility=ls_res.status,
            independent_check={
                "checked": ls_chk is not None,
                "passed": (ls_chk is not None and len(ls_chk.reasons) == 0),
                "reasons": ls_chk.reasons if ls_chk else ls_res.reasons,
            },
            safety_critic={"status": ls_critic.status, "issues": [i.model_dump(mode="json") for i in ls_critic.issues]},
            missing_information=ls_missing,
            uncertainty_and_limitations=["Modelled estimate only; requires Production Line Supervisor approval before schedule change."],
        )
    )

    # 2. Utilities maintenance window what-if
    if maintenance_problem is None:
        m_prob = MaintenanceProblem(
            tasks=[MaintenanceTask(
                task_id=f"maint-{assets[0].id if assets else 'asset'}",
                duration_slots=1, ready_slot=0, due_slot=4,
                production_windows=[Window(start=0, end=4)],
                crew_windows=[Window(start=0, end=4)],
                permit_windows=[Window(start=0, end=4)],
                resources=["crew:maint", assets[0].id if assets else "AC-01"],
                prerequisites=[],
                delay_cost_minor_per_slot=100,
            )],
            production_loss_minor_by_slot=[500, 400, 100, 100],
            energy_penalty_minor_by_slot=[50, 50, 20, 20],
        )
        m_missing = ["hypothetical_permit_and_crew_windows_assumed"]
    else:
        m_prob = maintenance_problem
        m_missing = []
    m_res = solve_maintenance(m_prob)
    m_chk = check_maintenance_schedule(m_prob, m_res.assignments) if m_res.assignments else (m_res.reasons, None, [])
    m_critic = critique_option(
        db,
        case=case,
        recommendation={"domain": "utilities", "restricted_action_type": "equipment_isolation", "approval_required": True, "evidence_ids": []},
        now_utc=now,
    )
    alternatives.append(
        WhatIfOptionOutcome(
            scenario_id=f"whatif-ut-{uuid.uuid4().hex[:8]}",
            case_reference=case.case_code,
            plant_id=plant_id,
            is_synthetic=case.is_synthetic,
            option_kind="utilities_maintenance",
            input_snapshot={"task_count": len(m_prob.tasks), "affected_lines": [line.id for line in lines]},
            assumptions=["Modelled production & permit window overlap; live site LOTO validation remains mandatory."],
            constraints=["non_overlapping_resources", "active_permit_window"],
            estimated_operational_impact={"assignments": [a.model_dump(mode="json") for a in m_res.assignments]},
            estimated_cost=round(m_res.cost_minor / 100.0, 2) if m_res.cost_minor is not None else None,
            currency_code=plant.currency_code,
            feasibility=m_res.status,
            independent_check={"checked": bool(m_res.assignments), "passed": len(m_chk[0]) == 0, "reasons": m_chk[0]},
            safety_critic={"status": m_critic.status, "issues": [i.model_dump(mode="json") for i in m_critic.issues]},
            missing_information=m_missing,
            uncertainty_and_limitations=["Modelled maintenance estimate; requires equipment isolation approval & valid PTW."],
        )
    )

    # 3. Workforce shift-cover what-if
    if shift_cover_problem is None:
        v_id = vendors[0].id if vendors else None
        v_caps = {v_id: max(0, int(vendors[0].contract_headcount_cap or 1))} if v_id else {}
        sc_prob = ShiftCoverProblem(
            demands=[StaffingDemand(demand_id=lines[0].id if lines else "LN-A", headcount=1, minutes=60)],
            candidates=[
                StaffingCandidate(
                    employee_id="whatif-internal-cand",
                    demand_id=lines[0].id if lines else "LN-A",
                    assignable_minutes=120,
                    weekly_off=False,
                    requires_approval=True,
                    overtime_cost_minor=5000,
                    vendor_cost_minor=0,
                    recent_overtime_minutes=0,
                    vendor_id=None,
                ),
                *(
                    [StaffingCandidate(
                        employee_id="whatif-vendor-cand",
                        demand_id=lines[0].id if lines else "LN-A",
                        assignable_minutes=120,
                        weekly_off=False,
                        requires_approval=True,
                        overtime_cost_minor=0,
                        vendor_cost_minor=8000,
                        recent_overtime_minutes=0,
                        vendor_id=v_id,
                    )]
                    if v_id else []
                ),
            ],
            vendor_caps=v_caps,
        )
        sc_missing = ["illustrative_candidate_pool_without_live_hrms_binding"]
    else:
        sc_prob = shift_cover_problem
        sc_missing = []
    sc_res = solve_shift_cover(sc_prob)
    sc_chk = check_coverage(sc_prob, sc_res.assignments) if sc_res.assignments else (sc_res.reasons, sc_res.uncovered)
    sc_critic = critique_option(
        db,
        case=case,
        recommendation={"domain": "workforce", "restricted_action_type": "reassignment", "approval_required": True, "evidence_ids": []},
        now_utc=now,
    )
    sc_cost_minor = (sc_res.overtime_cost_minor or 0) + (sc_res.vendor_cost_minor or 0)
    alternatives.append(
        WhatIfOptionOutcome(
            scenario_id=f"whatif-wf-{uuid.uuid4().hex[:8]}",
            case_reference=case.case_code,
            plant_id=plant_id,
            is_synthetic=case.is_synthetic,
            option_kind="workforce_shift_cover",
            input_snapshot={"demand_count": len(sc_prob.demands), "candidate_count": len(sc_prob.candidates)},
            assumptions=["Modelled overtime vs vendor standby cost; excludes demographics."],
            constraints=["vendor_headcount_caps", "working_hour_limits"],
            estimated_operational_impact={"uncovered": sc_res.uncovered, "assignment_count": len(sc_res.assignments)},
            estimated_cost=round(sc_cost_minor / 100.0, 2) if sc_res.assignments else None,
            currency_code=plant.currency_code,
            feasibility=sc_res.status,
            independent_check={"checked": bool(sc_res.assignments), "passed": len(sc_chk[0]) == 0, "reasons": sc_chk[0]},
            safety_critic={"status": sc_critic.status, "issues": [i.model_dump(mode="json") for i in sc_critic.issues]},
            missing_information=sc_missing,
            uncertainty_and_limitations=["Modelled staffing simulation; requires Workforce Coordinator approval."],
        )
    )

    return WhatIfComparisonResult(
        case_id=case.id,
        case_code=case.case_code,
        plant_id=plant_id,
        is_synthetic=case.is_synthetic,
        evaluated_at_utc=now,
        alternatives=alternatives,
    )
