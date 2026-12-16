"""Optimize maintenance windows with bounded integer costs and independent checking."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    start: int = Field(ge=0, lt=96)
    end: int = Field(gt=0, le=96)

    @model_validator(mode="after")
    def valid_window(self):
        if self.end <= self.start:
            raise ValueError("Maintenance windows must have positive duration")
        return self


class MaintenanceTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str
    duration_slots: int = Field(ge=1, le=48)
    ready_slot: int = Field(ge=0, le=96)
    due_slot: int = Field(ge=0, le=96)
    production_windows: list[Window] = Field(max_length=30)
    crew_windows: list[Window] = Field(max_length=30)
    permit_windows: list[Window] = Field(max_length=30)
    resources: list[str] = Field(min_length=2, max_length=64)
    prerequisites: list[str] = Field(max_length=12)
    delay_cost_minor_per_slot: int = Field(ge=0, le=10**7)


class MaintenanceProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tasks: list[MaintenanceTask] = Field(min_length=1, max_length=12)
    production_loss_minor_by_slot: list[int] = Field(min_length=1, max_length=96)
    energy_penalty_minor_by_slot: list[int] = Field(min_length=1, max_length=96)
    resource_capacity_slots: dict[str, int] = Field(default_factory=dict, max_length=24)

    @model_validator(mode="after")
    def validate_problem(self):
        if len(self.energy_penalty_minor_by_slot) != len(self.production_loss_minor_by_slot):
            raise ValueError("Cost arrays must cover the same horizon")
        if any(not 0 <= cost <= 10**7 for cost in (*self.production_loss_minor_by_slot, *self.energy_penalty_minor_by_slot)):
            raise ValueError("Scenario costs outside supported bounds")
        if any(not 0 <= slots <= 96 for slots in self.resource_capacity_slots.values()):
            raise ValueError("Resource time capacity outside supported bounds")
        task_ids = {task.task_id for task in self.tasks}
        if len(task_ids) != len(self.tasks):
            raise ValueError("Maintenance task IDs must be unique")
        for task in self.tasks:
            if task.task_id in task.prerequisites or not set(task.prerequisites) <= task_ids:
                raise ValueError("Maintenance task prerequisites must reference other planned tasks")
        return self


class MaintenanceAssignment(BaseModel):
    task_id: str
    start_slot: int
    end_slot: int


class MaintenanceResult(BaseModel):
    status: Literal["optimal", "feasible", "infeasible", "timeout", "unavailable", "unknown", "checker_rejected"]
    assignments: list[MaintenanceAssignment] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    binding_constraints: list[str] = Field(default_factory=list)
    cost_minor: int | None = None
    solve_time_ms: int = 0


def check_maintenance_schedule(
    problem: MaintenanceProblem, assignments: list[MaintenanceAssignment],
) -> tuple[list[str], int | None, list[str]]:
    specs = {task.task_id: task for task in problem.tasks}
    by_task = {row.task_id: row for row in assignments}
    if len(by_task) != len(assignments) or by_task.keys() != specs.keys():
        return ["task_assignments_incomplete_or_duplicated"], None, []
    occupied: set[tuple[str, int]] = set()
    reasons = []
    binding = []
    used_capacity: dict[str, int] = {}
    cost = 0
    horizon = len(problem.production_loss_minor_by_slot)
    for row in assignments:
        task = specs[row.task_id]
        start, end = row.start_slot, row.end_slot
        if not (
            task.ready_slot <= start < end <= min(task.due_slot, horizon)
            and end - start == task.duration_slots
        ):
            reasons.append(f"duration_readiness_or_deadline:{row.task_id}")
            continue
        for label, windows in (("production", task.production_windows),
                               ("crew", task.crew_windows), ("permit", task.permit_windows)):
            if not any(window.start <= start and end <= window.end for window in windows):
                reasons.append(f"{label}_window:{row.task_id}")
            elif any(window.start == start or window.end == end for window in windows):
                binding.append(f"{label}_boundary:{row.task_id}")
        for prerequisite in task.prerequisites:
            prior_end = by_task[prerequisite].end_slot
            if prior_end > start:
                reasons.append(f"prerequisite_not_finished:{row.task_id}:{prerequisite}")
            elif prior_end == start:
                binding.append(f"prerequisite_boundary:{row.task_id}:{prerequisite}")
        for resource in sorted(set(task.resources)):
            used_capacity[resource] = used_capacity.get(resource, 0) + end - start
            intervals = {(resource, slot) for slot in range(start, end)}
            if intervals & occupied:
                reasons.append(f"overlapping_resource:{row.task_id}:{resource}")
            occupied.update(intervals)
        cost += (
            sum(problem.production_loss_minor_by_slot[start:end])
            + sum(problem.energy_penalty_minor_by_slot[start:end])
            + (start - task.ready_slot) * task.delay_cost_minor_per_slot
        )
    for resource, slots in problem.resource_capacity_slots.items():
        if used_capacity.get(resource, 0) > slots:
            reasons.append(f"resource_capacity_exceeded:{resource}")
        elif used_capacity.get(resource, 0) == slots:
            binding.append(f"resource_capacity:{resource}")
    return reasons, None if reasons else cost, sorted(set(binding))


def solve_maintenance(problem: MaintenanceProblem) -> MaintenanceResult:
    try:
        from ortools.sat.python import cp_model
    except ImportError:
        return MaintenanceResult(status="unavailable", reasons=["ortools_unavailable"], solve_time_ms=0)

    model = cp_model.CpModel()
    start_vars = {}
    by_resource: dict[str, list] = {}
    cost_terms = []
    horizon = len(problem.production_loss_minor_by_slot)
    exceeded = [
        resource for resource, limit in problem.resource_capacity_slots.items()
        if sum(task.duration_slots for task in problem.tasks if resource in task.resources) > limit
    ]
    if exceeded:
        return MaintenanceResult(status="infeasible", reasons=[f"resource_capacity_exceeded:{key}" for key in exceeded])
    for task in sorted(problem.tasks, key=lambda item: item.task_id):
        options = []
        for start in range(task.ready_slot, min(task.due_slot, horizon) - task.duration_slots + 1):
            end = start + task.duration_slots
            if not all(
                any(window.start <= start and end <= window.end for window in windows)
                for windows in (task.production_windows, task.crew_windows, task.permit_windows)
            ):
                continue
            flag = model.new_bool_var(f"start_{task.task_id}_{start}")
            options.append((start, flag))
            cost_terms.append(flag * (
                sum(problem.production_loss_minor_by_slot[start:end])
                + sum(problem.energy_penalty_minor_by_slot[start:end])
                + (start - task.ready_slot) * task.delay_cost_minor_per_slot
            ))
        if not options:
            return MaintenanceResult(status="infeasible", reasons=[f"no_overlapping_legal_window:{task.task_id}"])
        model.add_exactly_one(flag for _, flag in options)
        start_var = model.new_int_var(0, horizon, f"task_{task.task_id}")
        model.add(start_var == sum(start * flag for start, flag in options))
        start_vars[task.task_id] = start_var
        interval = model.new_fixed_size_interval_var(start_var, task.duration_slots, f"window_{task.task_id}")
        for resource in sorted(set(task.resources)):
            by_resource.setdefault(resource, []).append(interval)
    for intervals in by_resource.values():
        model.add_no_overlap(intervals)
    by_task = {task.task_id: task for task in problem.tasks}
    for task in problem.tasks:
        for predecessor in task.prerequisites:
            model.add(start_vars[task.task_id] >= start_vars[predecessor] + by_task[predecessor].duration_slots)
    model.minimize(sum(cost_terms))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_deterministic_time = 0.5
    solver.parameters.max_time_in_seconds = 2
    status = solver.solve(model)
    elapsed = round(solver.wall_time * 1000)
    if status == cp_model.INFEASIBLE:
        return MaintenanceResult(status="infeasible", reasons=["resource_windows_or_dependencies_conflict"], solve_time_ms=elapsed)
    if status == cp_model.UNKNOWN:
        return MaintenanceResult(status="timeout", reasons=["solver_time_limit_or_unknown"], solve_time_ms=elapsed)
    if status not in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
        return MaintenanceResult(status="unavailable", reasons=["solver_did_not_return_a_schedule"], solve_time_ms=elapsed)
    assignments = [
        MaintenanceAssignment(task_id=key, start_slot=start, end_slot=start + by_task[key].duration_slots)
        for key, start in ((key, solver.value(value)) for key, value in sorted(start_vars.items()))
    ]
    failures, cost, binding = check_maintenance_schedule(problem, assignments)
    if failures:
        return MaintenanceResult(status="checker_rejected", reasons=failures, solve_time_ms=elapsed)
    return MaintenanceResult(
        status="optimal" if status == cp_model.OPTIMAL else "feasible", assignments=assignments,
        cost_minor=cost, binding_constraints=binding, solve_time_ms=elapsed,
    )
