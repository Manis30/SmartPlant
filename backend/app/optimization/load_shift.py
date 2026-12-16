"""Integer CP-SAT model for a fixed-duration electrical load schedule."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SLOT_MINUTES = 15
_MAX_WATTS = 30_000_000
_MAX_RATE = 1_000_000


class FlexibleLoad(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    load_id: str = Field(min_length=1, max_length=48)
    power_watts: int = Field(gt=0, le=_MAX_WATTS)
    duration_slots: int = Field(gt=0, le=96)
    release_slot: int = Field(ge=0, lt=96)
    due_slot: int = Field(gt=0, le=96)
    critical: bool = False
    fixed_start_slot: int | None = Field(default=None, ge=0, lt=96)
    production_order_id: str | None = Field(default=None, min_length=1, max_length=48)

    @model_validator(mode="after")
    def require_fixed_critical_start(self):
        if self.critical and self.fixed_start_slot is None:
            raise ValueError("Critical loads require a fixed start slot")
        return self


class LoadShiftProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    loads: list[FlexibleLoad] = Field(min_length=1, max_length=24)
    baseline_watts: list[int] = Field(min_length=1, max_length=96)
    tariff_milli_per_kwh: list[int] = Field(min_length=1, max_length=96)
    demand_cap_watts: int = Field(gt=0, le=_MAX_WATTS)
    demand_charge_milli_per_kw: int = Field(ge=0, le=_MAX_RATE)
    prior_billed_peak_watts: int = Field(ge=0, le=_MAX_WATTS)

    @model_validator(mode="after")
    def validate_horizon(self):
        if len(self.baseline_watts) != len(self.tariff_milli_per_kwh):
            raise ValueError("Baseline and tariff horizons must have the same number of slots")
        if any(not 0 <= value <= _MAX_WATTS for value in self.baseline_watts):
            raise ValueError("Baseline watts outside supported bounds")
        if any(abs(value) > _MAX_RATE for value in self.tariff_milli_per_kwh):
            raise ValueError("Tariff rate outside supported bounds")
        if len({load.load_id for load in self.loads}) != len(self.loads):
            raise ValueError("Load IDs must be unique")
        return self


class LoadAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    load_id: str
    start_slot: int
    end_slot: int


class LoadShiftResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["optimal", "feasible", "infeasible", "timeout", "unavailable", "unknown", "checker_rejected"]
    assignments: list[LoadAssignment] = Field(default_factory=list)
    demand_watts_by_slot: list[int] = Field(default_factory=list)
    binding_constraints: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    objective_numerator: int | None = None
    objective_denominator: Literal[60_000_000] = 60_000_000
    solve_time_ms: int


def _allowed_starts(load: FlexibleLoad, horizon: int) -> list[int]:
    last = min(load.due_slot, horizon) - load.duration_slots
    if load.fixed_start_slot is not None:
        return [load.fixed_start_slot] if load.release_slot <= load.fixed_start_slot <= last else []
    return list(range(load.release_slot, last + 1))


def solve_load_shift(problem: LoadShiftProblem) -> LoadShiftResult:
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return LoadShiftResult(status="unavailable", reasons=["ortools_unavailable"], solve_time_ms=0)

    from app.optimization.checker import check_load_schedule

    horizon = len(problem.baseline_watts)
    load_choices = [(load, _allowed_starts(load, horizon)) for load in sorted(problem.loads, key=lambda item: item.load_id)]
    reasons = [f"no_legal_start:{load.load_id}" for load, choices in load_choices if not choices]
    reasons.extend(f"baseline_exceeds_cap:{slot}" for slot, watts in enumerate(problem.baseline_watts)
                   if watts > problem.demand_cap_watts)
    if reasons:
        return LoadShiftResult(status="infeasible", reasons=reasons, solve_time_ms=0)

    model = cp_model.CpModel()
    terms_by_slot: list[list] = [[] for _ in range(horizon)]
    variables = {}
    for load, starts in load_choices:
        variables[load.load_id] = [(start, model.new_bool_var(f"start_{load.load_id}_{start}")) for start in starts]
        model.add_exactly_one(flag for _, flag in variables[load.load_id])
        for start, flag in variables[load.load_id]:
            for slot in range(start, start + load.duration_slots):
                terms_by_slot[slot].append(load.power_watts * flag)

    demand = []
    for slot, terms in enumerate(terms_by_slot):
        total = model.new_int_var(problem.baseline_watts[slot], problem.demand_cap_watts, f"demand_{slot}")
        model.add(total == problem.baseline_watts[slot] + sum(terms))
        demand.append(total)
    peak = model.new_int_var(
        problem.prior_billed_peak_watts,
        max(problem.prior_billed_peak_watts, problem.demand_cap_watts),
        "billed_peak",
    )
    model.add_max_equality(peak, [*demand, problem.prior_billed_peak_watts])
    energy = sum(watts * rate * SLOT_MINUTES for watts, rate in zip(demand, problem.tariff_milli_per_kwh, strict=True))
    demand_charge = (peak - problem.prior_billed_peak_watts) * problem.demand_charge_milli_per_kw * 60
    model.minimize(energy + demand_charge)

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_deterministic_time = 0.5
    solver.parameters.max_time_in_seconds = 2.0
    status = solver.solve(model)
    solve_time_ms = round(solver.wall_time * 1000)
    if status == cp_model.INFEASIBLE:
        return LoadShiftResult(status="infeasible", reasons=["windows_and_demand_cap_conflict"], solve_time_ms=solve_time_ms)
    if status == cp_model.UNKNOWN:
        return LoadShiftResult(status="timeout", reasons=["solver_time_limit_or_unknown"], solve_time_ms=solve_time_ms)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return LoadShiftResult(status="unavailable", reasons=["solver_did_not_return_a_schedule"], solve_time_ms=solve_time_ms)
    assignments = []
    for load, _ in load_choices:
        start = next(value for value, flag in variables[load.load_id] if solver.boolean_value(flag))
        assignments.append(LoadAssignment(load_id=load.load_id, start_slot=start, end_slot=start + load.duration_slots))
    checked = check_load_schedule(problem, assignments)
    if checked.reasons:
        return LoadShiftResult(status="checker_rejected", reasons=checked.reasons, solve_time_ms=solve_time_ms)
    if checked.demand != [solver.value(slot) for slot in demand] or solver.value(peak) != max(
        problem.prior_billed_peak_watts, max(checked.demand),
    ):
        return LoadShiftResult(
            status="checker_rejected", reasons=["reconstructed_demand_disagrees_with_solver"], solve_time_ms=solve_time_ms,
        )
    return LoadShiftResult(
        status="optimal" if status == cp_model.OPTIMAL else "feasible", assignments=assignments,
        demand_watts_by_slot=checked.demand, objective_numerator=checked.objective,
        binding_constraints=checked.binding, solve_time_ms=solve_time_ms,
    )
