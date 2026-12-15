from app.optimization.shift_cover import StaffingCandidate, StaffingDemand, ShiftCoverProblem, check_coverage, solve_shift_cover


def _candidate(employee, demand, *, vendor=None, minutes=120, weekly_off=False):
    return StaffingCandidate(
        employee_id=employee, demand_id=demand, assignable_minutes=minutes,
        weekly_off=weekly_off, requires_approval=vendor is not None,
        overtime_cost_minor=0, vendor_cost_minor=50 if vendor else 0,
        recent_overtime_minutes=0, vendor_id=vendor,
    )


def test_shift_cover_preserves_coverage_before_minimizing_vendor_cost():
    problem = ShiftCoverProblem(
        demands=[StaffingDemand(demand_id=key, headcount=1, minutes=60) for key in ("A", "B")],
        candidates=[_candidate("internal", "A"), _candidate("internal", "B"), _candidate("vendor", "A", vendor="V")],
        vendor_caps={"V": 1},
    )
    result = solve_shift_cover(problem)
    assert result.status == "optimal"
    assert result.uncovered == {"A": 0, "B": 0}
    assert [(row.employee_id, row.demand_id) for row in result.assignments] == [("vendor", "A"), ("internal", "B")]
    assert result.vendor_cost_minor == 50


def test_independent_checker_blocks_weekly_off_insufficient_hours_and_vendor_cap():
    candidates = [
        _candidate("off", "A", weekly_off=True),
        _candidate("short", "A", minutes=20),
        _candidate("vendor", "A", vendor="V"),
    ]
    problem = ShiftCoverProblem(
        demands=[StaffingDemand(demand_id="A", headcount=3, minutes=60)],
        candidates=candidates,
        vendor_caps={"V": 0},
    )
    assert check_coverage(problem, candidates)[0] == [
        "working_time_or_availability:A", "working_time_or_availability:A", "vendor_capacity_exceeded:V",
    ]
    result = solve_shift_cover(problem)
    assert result.assignments == []
    assert result.uncovered == {"A": 3}
