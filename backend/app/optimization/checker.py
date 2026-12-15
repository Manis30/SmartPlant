"""Reconstruct demand, constraints and cost without consulting the CP-SAT model."""
from dataclasses import dataclass

from app.optimization.load_shift import SLOT_MINUTES, LoadAssignment, LoadShiftProblem


@dataclass(frozen=True)
class ScheduleCheck:
    reasons: list[str]
    binding: list[str]
    demand: list[int]
    objective: int | None


def check_load_schedule(problem: LoadShiftProblem, assignments: list[LoadAssignment]) -> ScheduleCheck:
    demand = problem.baseline_watts.copy()
    specs = {load.load_id: load for load in problem.loads}
    seen: set[str] = set()
    reasons: list[str] = []
    binding: list[str] = []
    for row in assignments:
        spec = specs.get(row.load_id)
        if spec is None or row.load_id in seen:
            reasons.append(f"unknown_or_duplicate_assignment:{row.load_id}")
            continue
        seen.add(row.load_id)
        if not (
            spec.release_slot <= row.start_slot < row.end_slot <= min(spec.due_slot, len(demand))
            and row.end_slot - row.start_slot == spec.duration_slots
            and (spec.fixed_start_slot is None or row.start_slot == spec.fixed_start_slot)
        ):
            reasons.append(f"invalid_assignment_window:{row.load_id}")
            continue
        for slot in range(row.start_slot, row.end_slot):
            demand[slot] += spec.power_watts
        if row.end_slot == spec.due_slot:
            binding.append(f"due_slot:{row.load_id}")
        if spec.fixed_start_slot is not None:
            binding.append(f"fixed_start:{row.load_id}")
    reasons.extend(f"missing_assignment:{key}" for key in sorted(specs.keys() - seen))
    reasons.extend(f"demand_cap_exceeded:{slot}" for slot, watts in enumerate(demand) if watts > problem.demand_cap_watts)
    binding.extend(f"demand_cap:{slot}" for slot, watts in enumerate(demand) if watts == problem.demand_cap_watts)
    if reasons:
        return ScheduleCheck(reasons, binding, demand, None)
    energy = sum(watts * rate * SLOT_MINUTES for watts, rate in zip(demand, problem.tariff_milli_per_kwh, strict=True))
    incremental_peak = max(0, max(demand) - problem.prior_billed_peak_watts)
    objective = energy + incremental_peak * problem.demand_charge_milli_per_kw * 60
    return ScheduleCheck([], binding, demand, objective)
