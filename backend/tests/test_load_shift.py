from app.optimization.checker import check_load_schedule
from app.optimization.load_shift import FlexibleLoad, LoadAssignment, LoadShiftProblem, solve_load_shift


def test_cheapest_slot_and_cost_are_checked():
    problem = LoadShiftProblem(
        loads=[FlexibleLoad(load_id="washer", power_watts=1000, duration_slots=1, release_slot=0, due_slot=3)],
        baseline_watts=[0, 0, 0], tariff_milli_per_kwh=[3000, 1000, 2000],
        demand_cap_watts=1000, demand_charge_milli_per_kw=5000, prior_billed_peak_watts=1000,
    )
    result = solve_load_shift(problem)
    assert result.status == "optimal"
    assert result.assignments == [LoadAssignment(load_id="washer", start_slot=1, end_slot=2)]
    assert result.objective_numerator == 15_000_000
    assert result.objective_denominator == 60_000_000
    assert "demand_cap:1" in result.binding_constraints


def test_checker_rejects_moved_critical_load_and_cap_violation():
    problem = LoadShiftProblem(
        loads=[
            FlexibleLoad(load_id="critical", power_watts=1000, duration_slots=1,
                         release_slot=0, due_slot=2, critical=True, fixed_start_slot=0),
            FlexibleLoad(load_id="flexible", power_watts=1000, duration_slots=1, release_slot=0, due_slot=2),
        ],
        baseline_watts=[0, 0], tariff_milli_per_kwh=[1000, 0],
        demand_cap_watts=1000, demand_charge_milli_per_kw=0, prior_billed_peak_watts=0,
    )
    moved = check_load_schedule(problem, [
        LoadAssignment(load_id="critical", start_slot=1, end_slot=2),
        LoadAssignment(load_id="flexible", start_slot=0, end_slot=1),
    ])
    assert moved.reasons == ["invalid_assignment_window:critical"]
    overlap = check_load_schedule(problem, [
        LoadAssignment(load_id="critical", start_slot=0, end_slot=1),
        LoadAssignment(load_id="flexible", start_slot=0, end_slot=1),
    ])
    assert overlap.reasons == ["demand_cap_exceeded:0"]
    feasible = solve_load_shift(problem)
    assert feasible.demand_watts_by_slot == [1000, 1000]


def test_conflicting_windows_return_infeasible_without_assignments():
    problem = LoadShiftProblem(
        loads=[FlexibleLoad(load_id=name, power_watts=600, duration_slots=1, release_slot=0, due_slot=1)
               for name in ("first", "second")],
        baseline_watts=[0], tariff_milli_per_kwh=[1000], demand_cap_watts=1000,
        demand_charge_milli_per_kw=0, prior_billed_peak_watts=0,
    )
    result = solve_load_shift(problem)
    assert result.status == "infeasible"
    assert result.assignments == []
