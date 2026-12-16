"""Bounded CP-SAT staffing coverage with separately checked assignments."""
from __future__ import annotations

from collections import Counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StaffingDemand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    demand_id: str = Field(min_length=1, max_length=48)
    headcount: int = Field(ge=1, le=20)
    minutes: int = Field(ge=1, le=720)


class StaffingCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    employee_id: str
    demand_id: str
    assignable_minutes: int = Field(ge=0, le=1440)
    weekly_off: bool
    requires_approval: bool
    overtime_cost_minor: int = Field(ge=0, le=10**9)
    vendor_cost_minor: int = Field(ge=0, le=10**9)
    recent_overtime_minutes: int = Field(ge=0, le=10080)
    vendor_id: str | None = None


class ShiftCoverProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    demands: list[StaffingDemand] = Field(min_length=1, max_length=12)
    candidates: list[StaffingCandidate] = Field(max_length=3000)
    vendor_caps: dict[str, int] = Field(max_length=250)

    @model_validator(mode="after")
    def unique_candidates_and_demands(self):
        demand_ids = {row.demand_id for row in self.demands}
        keys = {(row.employee_id, row.demand_id) for row in self.candidates}
        if len(demand_ids) != len(self.demands) or len(keys) != len(self.candidates):
            raise ValueError("Duplicate workforce demand or candidate edge")
        if any(row.demand_id not in demand_ids for row in self.candidates):
            raise ValueError("An eligibility edge references unknown demand")
        if any(not 0 <= cap <= 500 for cap in self.vendor_caps.values()):
            raise ValueError("Vendor capacity is outside supported bounds")
        return self


class ShiftCoverResult(BaseModel):
    status: Literal["optimal", "feasible", "infeasible", "timeout", "unavailable", "unknown", "checker_rejected"]
    assignments: list[StaffingCandidate] = Field(default_factory=list)
    uncovered: dict[str, int] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    optimized_priorities: list[str] = Field(default_factory=list)
    overtime_cost_minor: int | None = None
    vendor_cost_minor: int | None = None
    solve_time_ms: int = 0


def check_coverage(problem: ShiftCoverProblem, assignments: list[StaffingCandidate]) -> tuple[list[str], dict[str, int]]:
    demands = {row.demand_id: row for row in problem.demands}
    eligibility = {(row.employee_id, row.demand_id): row for row in problem.candidates}
    employees: set[str] = set()
    covered: Counter[str] = Counter()
    vendors: Counter[str] = Counter()
    failures = []
    for row in assignments:
        if eligibility.get((row.employee_id, row.demand_id)) != row or row.employee_id in employees:
            failures.append("unverified_or_duplicate_employee")
            continue
        employees.add(row.employee_id)
        if row.weekly_off or row.assignable_minutes < demands[row.demand_id].minutes:
            failures.append(f"working_time_or_availability:{row.demand_id}")
        if row.vendor_id:
            vendors[row.vendor_id] += 1
        covered[row.demand_id] += 1
    for vendor_id, total in vendors.items():
        if total > problem.vendor_caps.get(vendor_id, 0):
            failures.append(f"vendor_capacity_exceeded:{vendor_id}")
    uncovered = {key: value.headcount - covered[key] for key, value in demands.items()}
    if any(value < 0 for value in uncovered.values()):
        failures.append("assignments_exceed_requested_headcount")
    return failures, uncovered


def solve_shift_cover(problem: ShiftCoverProblem) -> ShiftCoverResult:
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return ShiftCoverResult(status="unavailable", reasons=["ortools_unavailable"], solve_time_ms=0)

    model = cp_model.CpModel()
    demand_map = {row.demand_id: row for row in problem.demands}
    candidates = sorted(
        (row for row in problem.candidates if not row.weekly_off
         and row.assignable_minutes >= demand_map[row.demand_id].minutes
         and (row.vendor_id is None or problem.vendor_caps.get(row.vendor_id, 0) > 0)),
        key=lambda row: (row.demand_id, row.employee_id),
    )
    if not candidates:
        return ShiftCoverResult(status="optimal", uncovered={k: v.headcount for k, v in demand_map.items()},
                                reasons=["no_eligible_workers_within_configured_limits"])
    edges = [(row, model.new_bool_var(f"candidate_{i}")) for i, row in enumerate(candidates)]
    employees: dict[str, list] = {}
    vendors: dict[str, list] = {}
    demands: dict[str, list] = {}
    for row, variable in edges:
        employees.setdefault(row.employee_id, []).append(variable)
        demands.setdefault(row.demand_id, []).append(variable)
        if row.vendor_id:
            vendors.setdefault(row.vendor_id, []).append(variable)
    for terms in employees.values():
        model.add_at_most_one(terms)
    for key, terms in demands.items():
        model.add(sum(terms) <= demand_map[key].headcount)
    for key, terms in vendors.items():
        model.add(sum(terms) <= problem.vendor_caps[key])

    objectives = (
        ("maximize_coverage", -sum(variable for _, variable in edges)),
        ("minimize_overtime_cost", sum(row.overtime_cost_minor * var for row, var in edges)),
        ("minimize_vendor_cost", sum(row.vendor_cost_minor * var for row, var in edges)),
        ("balance_recent_overtime", sum(row.recent_overtime_minutes * var for row, var in edges)),
    )
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = 0.5
    solver.parameters.max_deterministic_time = 0.125
    optimized = []
    chosen = None
    elapsed = 0
    for label, objective in objectives:
        if isinstance(objective, int):
            optimized.append(label)
            continue
        model.minimize(objective)
        status = solver.solve(model)
        elapsed += round(solver.wall_time * 1000)
        if status == cp_model.INFEASIBLE and chosen is None:
            return ShiftCoverResult(status="infeasible", reasons=["workforce_constraints_infeasible"], solve_time_ms=elapsed)
        if status not in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
            break
        chosen = [row for row, variable in edges if solver.boolean_value(variable)]
        if status != cp_model.OPTIMAL:
            break
        optimized.append(label)
        model.add(objective == solver.value(objective))
    if chosen is None:
        return ShiftCoverResult(status="timeout", reasons=["solver_time_limit_or_unknown"], solve_time_ms=elapsed)
    failures, uncovered = check_coverage(problem, chosen)
    if failures:
        return ShiftCoverResult(status="checker_rejected", reasons=failures, solve_time_ms=elapsed)
    return ShiftCoverResult(
        status="optimal" if len(optimized) == len(objectives) else "feasible",
        assignments=chosen, uncovered=uncovered, optimized_priorities=optimized,
        overtime_cost_minor=sum(row.overtime_cost_minor for row in chosen),
        vendor_cost_minor=sum(row.vendor_cost_minor for row in chosen), solve_time_ms=elapsed,
        reasons=[f"unfilled_demand:{key}" for key, value in uncovered.items() if value],
    )
