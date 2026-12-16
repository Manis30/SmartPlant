"""WP-07 independent numeric verification for production reporting, OEE gating, overlapping downtime, and impact ledger."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.security import ActorContext
from app.models import (
    IncidentCase,
    LineBaselineSec,
    LineStateTransition,
    ProductionLine,
    ProductionOrder,
    SourceEvent,
)
from app.seed.seeder import reset_runtime_state, seed_plant_data
from app.services.impact_ledger import recalculate_case_impact_ledger, serialize_case_impact_ledger
from app.services.production_reporting import _merge_intervals, generate_daily_production_report
from app.services.recovery_coordinator import process_workforce_absence_event


def test_wp07_day_boundary_overlapping_downtime_good_units_and_strict_oee(worker_sessions) -> None:
    # Plant PL-01 timezone is Asia/Kolkata (+05:30).
    # Choose local 2026-12-16 04:30 IST = 2026-12-15 23:00 UTC -> local day started at 2026-12-15 18:30 UTC!
    now = datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc)
    pre_midnight_utc = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)  # 23:30 IST Dec 15 (must be excluded)
    t_open = datetime(2026, 12, 15, 19, 0, tzinfo=timezone.utc)          # 00:30 IST Dec 16 (30 min after midnight)
    t_stop1 = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
    t_stop2 = datetime(2026, 12, 15, 20, 15, tzinfo=timezone.utc)
    t_run1 = datetime(2026, 12, 15, 20, 45, tzinfo=timezone.utc)
    t_stop3 = datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc)
    t_run2 = datetime(2026, 12, 15, 21, 10, tzinfo=timezone.utc)
    t_close = datetime(2026, 12, 15, 22, 45, tzinfo=timezone.utc)

    # Pure unit test of _merge_intervals: [20:00..20:45] (45m via overlapping stop2) + [21:00..21:10] (10m) = 55.0m
    assert _merge_intervals([
        (t_stop1, t_stop1 + timedelta(minutes=30)),
        (t_stop2, t_run1),
        (t_stop3, t_run2),
    ]) == pytest.approx(55.0, abs=1e-4)

    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").order_by(ProductionLine.id)).all()
        assert len(lines) >= 2
        line_a, line_b = lines[0], lines[1]

        # Ensure known reviewed target and energy baseline SEC
        for o in db.scalars(select(ProductionOrder).where(ProductionOrder.plant_id == "PL-01")).all():
            db.delete(o)
        db.flush()
        db.add(
            ProductionOrder(
                id="ORD-WP07-A", plant_id="PL-01", line_id=line_a.id, order_code="PO-WP07-A",
                customer_name="Cust", product_name="Rotor", target_qty=400, completed_qty=9999,
                due_utc=now + timedelta(hours=8), urgency_tier="High", urgency_weight=1.5,
                revenue_per_hour=20000.0, status="In Progress", is_synthetic=True,
            )
        )
        line_a.rated_uph = 100.0
        baselines = db.scalars(select(LineBaselineSec).where(LineBaselineSec.plant_id == "PL-01")).all()
        expected_ei = (
            round(sum(float(b.baseline_sec) for b in baselines if b.baseline_sec is not None) / len([b for b in baselines if b.baseline_sec is not None]), 4)
            if baselines else None
        )

        # Line A: valid opening/closing counters + pre-midnight event (must be excluded!) + duplicate transition + 55m downtime
        stamps_a = [
            ("pre", pre_midnight_utc, "Running", 50, 5),
            ("open", t_open, "Running", 100, 10),
            ("stop1", t_stop1, "Stopped", None, None),
            ("stop2", t_stop2, "Degraded", None, None),
            ("run1", t_run1, "Running", None, None),
            ("stop3", t_stop3, "Stopped", None, None),
            ("run2", t_run2, "Running", None, None),
            ("dup", t_run2, "Running", None, None),
            ("close", t_close, "Running", 370, 40),
        ]
        for label, ts, status, gtot, stot in stamps_a:
            sev = SourceEvent(
                id=str(uuid4()), plant_id="PL-01", case_id=None, source_domain="mes",
                source_id=f"wp07-{label}-{uuid4().hex[:5]}", event_type="line_state", payload={},
                occurred_at_utc=ts, received_at_utc=ts, idempotency_key=f"wp07-{label}-{uuid4().hex[:6]}",
                dedupe_status="accepted", is_synthetic=True,
            )
            db.add(sev)
            db.flush()
            db.add(
                LineStateTransition(
                    id=str(uuid4()), plant_id="PL-01", line_id=line_a.id, source_event_id=sev.id,
                    observed_at_utc=ts, status=status, good_units_total=gtot, scrap_units_total=stot,
                    quality_status="good", is_synthetic=True,
                )
            )

        # Line B: running status ONLY without good/scrap counters -> must report actual_units=None and oee=None
        sev_b = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=None, source_domain="mes",
            source_id=f"wp07-b-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=t_open, received_at_utc=t_open, idempotency_key=f"wp07-b-{uuid4().hex[:6]}",
            dedupe_status="accepted", is_synthetic=True,
        )
        db.add(sev_b)
        db.flush()
        db.add(
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line_b.id, source_event_id=sev_b.id,
                observed_at_utc=t_open, status="Running", quality_status="good", is_synthetic=True,
            )
        )
        db.commit()

        rep = generate_daily_production_report(db, plant_id="PL-01", now_utc=now)
        assert rep.report_date_local == "2026-12-16"
        assert rep.energy_intensity_kwh_per_unit == expected_ei

        sum_a = next(s for s in rep.lines if s.line_id == line_a.id)
        sum_b = next(s for s in rep.lines if s.line_id == line_b.id)

        # Independent hand calculation for Line A:
        # Pre-midnight (100 good -> excluded!). Window opening=100, closing=370 => good_units=270.0; scrap=40-10=30.0
        # Target = 400.0 => variance = 270.0 - 400.0 = -130.0 (never polluted by Order completed_qty=9999!)
        # Downtime: (20:00..20:45 = 45m) + (21:00..21:10 = 10m) = 55.0m (overlap not double counted!)
        # Planned window: 18:30..23:00 UTC = 4.5h = 270 min. Run = 270 - 55 = 215 min (3.583333h).
        # A = 215/270 = 0.7963; P = ((270+30)/3.583333)/100 = 0.8372; Q = 270/300 = 0.9; OEE = 0.6000
        assert sum_a.good_units == pytest.approx(270.0, abs=1e-4)
        assert sum_a.scrap_units == pytest.approx(30.0, abs=1e-4)
        assert sum_a.actual_units == pytest.approx(270.0, abs=1e-4)
        assert sum_a.target_units == pytest.approx(400.0, abs=1e-4)
        assert sum_a.variance_units == pytest.approx(-130.0, abs=1e-4)
        assert sum_a.downtime_minutes == pytest.approx(55.0, abs=1e-2)
        assert sum_a.oee is not None
        assert sum_a.oee["availability"] == pytest.approx(215.0 / 270.0, abs=1e-3)
        assert sum_a.oee["performance"] == pytest.approx((300.0 / (215.0 / 60.0)) / 100.0, abs=1e-3)
        assert sum_a.oee["quality"] == pytest.approx(0.9, abs=1e-4)
        expected_oee = round((215.0 / 270.0), 4) * round(((300.0 / (215.0 / 60.0)) / 100.0), 4) * 0.9
        assert sum_a.oee["oee"] == pytest.approx(expected_oee, abs=2e-3)

        # Line B has no valid opening/closing counters -> MUST NOT invent actuals or OEE
        assert sum_b.actual_units is None
        assert sum_b.variance_units is None
        assert sum_b.oee is None


def test_wp07_impact_ledger_verified_vs_estimated_and_workforce_coverage(worker_sessions) -> None:
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    actor = ActorContext(role="Workforce Coordinator", actor_name="WP07 Coord", issuer="demo", subject="wp07-wf")

    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        # Create a workforce absence gap so staffing coverage gap & ledger provenance calculate cleanly
        process_workforce_absence_event(
            db,
            employee_id="E001",
            reason="Sick leave WP07",
            idempotency_key=f"wp07-wf-{uuid4().hex[:6]}",
            now_utc=now,
            actor=actor,
            plant_id="PL-01",
        )
        case = db.scalar(select(IncidentCase).where(IncidentCase.plant_id == "PL-01").order_by(IncidentCase.opened_at_utc.desc()).limit(1))
        assert case is not None

        entries1 = recalculate_case_impact_ledger(db, case=case, now_utc=now)
        entries2 = recalculate_case_impact_ledger(db, case=case, now_utc=now)
        assert len(entries1) == len(entries2)  # Idempotent recalculation: zero double-counting
        ser = serialize_case_impact_ledger(entries2, "Asia/Kolkata", "INR")
        assert ser["items"]
        for item in ser["items"]:
            # Open unverified case MUST NOT falsely promote modeled/measured values to verified savings
            if item["measure_key"] != "incident_occurrence":
                assert item["value_stage"] != "verified"
            assert item["unit"] and item["calculation_method"]
            assert "counterfactual_tier" in item
        db.commit()
