from datetime import timedelta

import pytest

from app.core.time_utils import utcnow
from app.models import Certification, Employee, EmployeeSkill, IncidentCase, Plant, RuleThreshold, Shift, SkillDefinition, WorkAction
from app.services.agents.workforce_agent import evaluate_workforce_candidates
from app.services.recovery_coordinator import _assert_live_action_assignee_eligible


def test_live_eligibility_uses_current_roster_and_certificate_at_decision_time(worker_sessions):
    now = utcnow()
    with worker_sessions() as db:
        plant = Plant(
            id="WP06-TEST", name="Example", short_name="Example", manufacturing_type="Assembly",
            timezone="Etc/UTC", currency_code="USD", currency_symbol="$", unit_system="metric",
            overtime_hourly_rate=27, is_synthetic=False,
        )
        db.add(plant)
        db.flush()
        shift = Shift(id="WP06-DAY", plant_id=plant.id, name="Day", start_hour=0, end_hour=0, label="Day")
        db.add(shift)
        db.add(SkillDefinition(plant_id=plant.id, code="Maintenance", requires_certification=False))
        db.add_all([
            RuleThreshold(plant_id=plant.id, key=key, category="workforce", value_num=value)
            for key, value in {
                "max_overtime_per_week": 20, "overtime_shift_length": 8, "workforce_rest_hours": 11,
                "workforce_roster_max_age_seconds": 3600, "workforce_overtime_multiplier": 1.5,
                "workforce_score_skill": 15, "workforce_score_on_shift": 25, "workforce_score_call_in": 5,
                "workforce_score_same_line": 10, "workforce_score_overtime_penalty": 0.7,
            }.items()
        ])
        db.flush()
        employee = Employee(
            id="WP06-TECH", plant_id=plant.id, name="Test technician", role="Technician", department="Maintenance",
            shift_id=shift.id, is_synthetic=False, ot_week_hours=3, hours_since_last_shift=13,
            rest_hours_as_of_utc=now, ot_week_as_of_utc=now,
        )
        db.add(employee)
        db.flush()
        db.add_all([EmployeeSkill(employee_id=employee.id, skill_name=code) for code in ("Maintenance", "LOTO")])
        db.flush()

        def evaluate():
            return evaluate_workforce_candidates(
                db, plant_id=plant.id, required_skill="Maintenance", target_shift=shift.id,
                need_loto=True, persist=False,
            )

        assert not evaluate()[0]
        cert = Certification(
            employee_id=employee.id, cert_name="LOTO", skill_name="Lockout/Tagout",
            expires_on=(now.date() - timedelta(days=1)).isoformat(), expired=False,
        )
        db.add(cert)
        db.flush()
        case = IncidentCase(id="live-case", plant_id=plant.id, is_synthetic=False)
        action = WorkAction(domain="workforce", action_kind="wf_assign", employee_id=employee.id,
                            required_skill_code="Maintenance", requires_loto=True)
        eligible, excluded = evaluate()
        assert not eligible
        assert "No current certification for 'LOTO'" in excluded[0].excluded_reasons
        with pytest.raises(ValueError, match="assignee no longer passes"):
            _assert_live_action_assignee_eligible(db, action=action, case=case, now_utc=now)
        cert.expires_on_date = now.date() + timedelta(days=1)
        cert.expired = True
        db.flush()
        assert evaluate()[0][0].employee_id == employee.id
        _assert_live_action_assignee_eligible(db, action=action, case=case, now_utc=now)
        employee.ot_week_as_of_utc = now - timedelta(hours=2)
        db.flush()
        assert "Missing or stale weekly overtime observation" in evaluate()[1][0].excluded_reasons
        employee.ot_week_as_of_utc = now
        employee.rest_hours_as_of_utc = None
        db.flush()
        assert "Missing or stale rest observation" in evaluate()[1][0].excluded_reasons
