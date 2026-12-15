from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from app.core.security import ActorContext
from app.core.time_utils import utcnow
from app.models import IncidentCase, Plant, ProductionLine, RecoveryVerificationWindow, RuleThreshold, SourceEvent, Zone
from app.services.recovery_coordinator import _run_recovery_verification_core
from app.services.recovery_windows import assess_series


def test_recovery_window_rejects_relapse_and_snapshot_gaps():
    start = utcnow()
    def point(at, good, seq):
        return (start + timedelta(seconds=at), good, str(seq))
    options = {"start": start, "end": start + timedelta(seconds=30), "max_gap": 11}
    assert assess_series("MES", [point(29, True, 1)], **options)["reason"] == "insufficient_observations"
    assert assess_series("MES", [point(0, True, 1), point(29, True, 2)], **options)["reason"] == "observation_gap"
    relapse = [point(0, True, 1), point(10, False, 2), point(20, True, 3), point(30, True, 4)]
    assert assess_series("MES", relapse, **options)["reason"] == "relapse"
    assert assess_series("MES", [(ts, True, id_) for ts, _, id_ in relapse], **options)["ok"]


def test_live_case_requires_sustained_mes_history(worker_sessions, monkeypatch):
    start = utcnow()
    with worker_sessions() as db:
        monkeypatch.setattr(db, "commit", db.flush)
        plant = Plant(
            id="WP10-TEST", name="Example", short_name="Example", manufacturing_type="Assembly",
            timezone="Etc/UTC", currency_code="USD", currency_symbol="$", unit_system="metric",
            overtime_hourly_rate=27, is_synthetic=False,
        )
        db.add(plant)
        db.flush()
        zone = Zone(id="WP10-Z", plant_id=plant.id, name="Test Zone", kind="Production", gx=0, gy=0)
        db.add(zone)
        db.flush()
        line = ProductionLine(
            id="WP10-L", plant_id=plant.id, short_code="WP10", name="Line", zone_id=zone.id,
            required_crew=2, rated_uph=50, base_kw=10, standby_frac=0.3, uses_compressed_air=False,
            unit_name="parts", status="running", output_factor=1, units_per_hour_actual=50, is_synthetic=False,
        )
        db.add(line)
        db.add_all([
            RuleThreshold(plant_id=plant.id, key=key, category="test", value_num=value)
            for key, value in {
                "recovery_hold_seconds": 30,
                "recovery_max_observation_gap_seconds": 11,
                "recovery_min_check_interval_seconds": 5,
                "max_verification_retries": 2,
                "recovery_min_output_factor": 0.9,
                "recovery_min_rate_fraction": 0.85,
                "run_state_min_value": 0.5,
                "downtime_attribution_lead_s": 900,
            }.items()
        ])
        db.flush()
        case = IncidentCase(
            id=str(uuid4()), case_code="CASE-WP10", plant_id=plant.id, title="Live case",
            primary_domain="production", domains_involved=["production"], affected_lines=[line.id],
            is_synthetic=False, status="Pending Verification", opened_at_utc=start - timedelta(minutes=1),
        )
        db.add(case)
        db.flush()

        def observe(at):
            received = start + timedelta(seconds=at)
            db.add(SourceEvent(
                id=str(uuid4()), plant_id=plant.id, line_id=line.id, source_domain="production",
                event_type="MES_PRODUCTION_CONTEXT", idempotency_key=f"window-{at}",
                occurred_at_utc=received, received_at_utc=received, is_synthetic=False,
                payload={"status": "running", "units_per_hour_actual": 50, "output_factor": 1},
            ))
            db.flush()

        def verify(at):
            checked = start + timedelta(seconds=at)
            return _run_recovery_verification_core(
                db, case_id=case.id, plant_id=plant.id, now_utc=checked, run_started_utc=checked,
                actor=ActorContext("Production Line Supervisor", "Fixture verifier"),
            )

        observe(0)
        assert verify(0)["status"] == "Verifying"
        assert verify(1)["deferred"] == "verification_rate_limited"
        assert verify(30)["status"] == "Pending Verification"
        assert case.verification_failures == 0

        observe(40)
        assert verify(40)["status"] == "Verifying"
        for second in (50, 60, 70):
            observe(second)
        assert verify(70)["status"] == "Closed"
        windows = db.scalars(select(RecoveryVerificationWindow).where(
            RecoveryVerificationWindow.case_id == case.id,
        ).order_by(RecoveryVerificationWindow.started_at_utc)).all()
        assert [window.status for window in windows] == ["blocked", "passed"]
        assert windows[-1].checks[-1]["sample_count"] == 4
