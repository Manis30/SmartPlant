from app.optimization.maintenance import (
    MaintenanceAssignment, MaintenanceProblem, MaintenanceTask, Window,
    check_maintenance_schedule, solve_maintenance,
)


def _task(key, *, ready=0, prerequisites=None, permit_end=5):
    return MaintenanceTask(
        task_id=key, duration_slots=1, ready_slot=ready, due_slot=5,
        production_windows=[Window(start=0, end=5)], crew_windows=[Window(start=0, end=5)],
        permit_windows=[Window(start=0, end=permit_end)], resources=["crew:A", "line:L"],
        prerequisites=prerequisites or [], delay_cost_minor_per_slot=3,
    )


def test_maintenance_optimizes_cost_after_parts_and_predecessor_constraints():
    problem = MaintenanceProblem(
        tasks=[_task("first", ready=1), _task("second", prerequisites=["first"], permit_end=4)],
        production_loss_minor_by_slot=[0, 50, 1, 2, 0], energy_penalty_minor_by_slot=[0, 0, 1, 0, 0],
    )
    result = solve_maintenance(problem)
    assert result.status == "optimal"
    assert [(row.task_id, row.start_slot) for row in result.assignments] == [("first", 2), ("second", 3)]
    assert result.cost_minor == 16


def test_maintenance_checker_rejects_conflicting_and_expired_permit_windows():
    problem = MaintenanceProblem(
        tasks=[_task("first"), _task("second", permit_end=1)],
        production_loss_minor_by_slot=[0] * 5, energy_penalty_minor_by_slot=[0] * 5,
    )
    reasons, cost, _ = check_maintenance_schedule(problem, [
        MaintenanceAssignment(task_id="first", start_slot=2, end_slot=3),
        MaintenanceAssignment(task_id="second", start_slot=2, end_slot=3),
    ])
    assert "permit_window:second" in reasons
    assert "overlapping_resource:second:crew:A" in reasons
    assert cost is None


def test_maintenance_rejects_crew_capacity_shortfall():
    problem = MaintenanceProblem(
        tasks=[_task("first"), _task("second")], resource_capacity_slots={"crew:A": 1},
        production_loss_minor_by_slot=[0] * 5, energy_penalty_minor_by_slot=[0] * 5,
    )
    result = solve_maintenance(problem)
    assert result.status == "infeasible"
    assert result.reasons == ["resource_capacity_exceeded:crew:A"]
    assert not result.assignments
