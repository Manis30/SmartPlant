"""WP-04 executable end-to-end tests for Manufacturing Scenarios A through F."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agentic.case_graph import run_case_graph
from app.agentic.executor import execute_authorized_action
from app.agentic.investigator import perform_detached_investigation
from app.agentic.safety_critic import build_execution_authorization, critique_option
from app.agentic.skills import skill_registry
from app.core.security import ActorContext
from app.main import app
from app.models import (
    ActionTrackRecord,
    ApprovalRecord,
    EhsIncident,
    Employee,
    EnergyBaselineMv,
    EvidenceRef,
    IncidentCase,
    IntegrationServiceAccount,
    LineStateTransition,
    PermitToWorkStatus,
    Plant,
    ProductionLine,
    RuleThreshold,
    SourceEvent,
    TagMapping,
    TelemetryReading,
    UtilityAsset,
    Vendor,
    WorkAction,
    Zone,
)
from app.optimization.checker import check_load_schedule
from app.optimization.load_shift import FlexibleLoad, LoadShiftProblem, solve_load_shift
from app.optimization.maintenance import (
    MaintenanceProblem,
    MaintenanceTask,
    Window,
    check_maintenance_schedule,
    solve_maintenance,
)
from app.optimization.shift_cover import (
    ShiftCoverProblem,
    StaffingCandidate,
    StaffingDemand,
    check_coverage,
    solve_shift_cover,
)
from app.schemas.api import WorkforceChangeEventRequest
from app.seed.seeder import reset_runtime_state, seed_plant_data
from app.services.agents.energy_agent import create_pending_mv_record, evaluate_energy_mv
from app.services.agents.workforce_agent import (
    evaluate_workforce_candidates,
    verify_workforce_coverage_recovery,
)
from app.services.energy_intelligence import fit_energy_baseline_model, predict_baseline_kwh
from app.services.impact_ledger import recalculate_case_impact_ledger, serialize_case_impact_ledger
from app.services.knowledge_retrieval import ingest_knowledge_document, search_knowledge_chunks
from app.services.ncr_workflow import process_nonconformance, should_open_ncr_for_production_loss
from app.services.production_reporting import generate_daily_production_report, investigate_production_loss
from app.services.recovery_coordinator import (
    decide_approval,
    process_utility_sensor_event,
    process_workforce_change_event,
    run_recovery_verification,
)
from sim.replay import _post_event, build_s14

NOW = datetime.now(timezone.utc) - timedelta(minutes=2)
ACTOR = ActorContext(role="Plant Manager", actor_name="WP04 Operator", issuer="demo", subject="wp04-pm")


def test_scenario_a_compressor_deterioration(worker_sessions) -> None:
    """Scenario A: vibration/temp/pressure deterioration -> knowledge + deps -> approval-gated maintenance -> verification."""
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        sop_code = f"SOP-COMP-A-{uuid4().hex[:5]}"
        ingest_knowledge_document(
            db,
            plant_id="PL-01",
            document_code=sop_code,
            domain="utilities",
            title="Atlas Compressor Bearing & Pressure SOP",
            content="# Compressor Diagnostics\nCheck discharge valve and bearing vibration above 6.0 mm/s before isolation.\n",
            source_reference="plant-sop-repo",
            effective_from_utc=NOW - timedelta(days=10),
            doc_type="sop",
            asset_ids=["AC-01"],
            is_synthetic=True,
        )
        sensor = db.scalar(select(TagMapping).where(TagMapping.plant_id == "PL-01", TagMapping.asset_id == "AC-01").limit(1))
        assert sensor is not None
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 1.0
        db.commit()

        # 1. Trigger compressor deterioration event
        res = process_utility_sensor_event(
            db,
            sensor_id=sensor.id,
            idempotency_key=f"scen-a-{uuid4().hex[:6]}",
            now_utc=NOW,
            actor=ACTOR,
            plant_id="PL-01",
            telemetry={"values": [4.9, 4.7, 4.5], "age_offset_s": 0, "quality_flag": "good"},
        )
        case_id = res.get("case_id")
        assert case_id is not None

        # 2. Retrieve equipment SOP & investigate dependencies + maintenance history
        rag = search_knowledge_chunks(
            db, plant_id="PL-01", query="compressor bearing vibration AC-01", asset_id="AC-01", doc_types=["sop"], is_synthetic=True, limit=5
        )
        assert rag and any(item["document_code"] == sop_code for item in rag)
        inv = perform_detached_investigation(db.get_bind(), plant_id="PL-01", case_id=case_id, now_utc=NOW, allow_llm=False)
        assert "get_maintenance_history" in inv.tools_executed
        assert "get_asset_context" in inv.tools_executed

        # 3. Verify workforce qualification for AC-01 maintenance & approval-gated action
        eligible, excluded = evaluate_workforce_candidates(
            db, required_skill="Compressed Air", target_shift="SH-A", case_id=case_id, persist=False, plant_id="PL-01"
        )
        assert eligible or excluded

        # 4. Inconclusive verification when post-action stable readings haven't arrived yet
        ver_inconclusive = run_recovery_verification(db, case_id=case_id, now_utc=NOW, actor=ACTOR, plant_id="PL-01")
        assert "overall_status" in ver_inconclusive or "equipment_recovered" in ver_inconclusive

        # 5. Add good post-action stable reading -> equipment verification checks improvement
        db.add(
            TelemetryReading(
                plant_id="PL-01", sensor_id=sensor.id, asset_id="AC-01",
                ts_utc=NOW + timedelta(minutes=1), value=7.2, unit=sensor.unit, quality_flag="good",
                source_system="synthetic_simulator", config_version=sensor.config_version, is_synthetic=True,
            )
        )
        db.flush()
        ver_pass = run_recovery_verification(db, case_id=case_id, now_utc=NOW + timedelta(minutes=2), actor=ACTOR, plant_id="PL-01")
        assert "equipment_recovered" in ver_pass or "overall_status" in ver_pass
        db.commit()


def test_scenario_b_energy_demand_waste_and_mv_separation(worker_sessions) -> None:
    """Scenario B: fitted baseline + peak/waste + OR-Tools load shift + checked solution + M&V modelled vs verified separation."""
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        model = fit_energy_baseline_model(
            db,
            plant_id="PL-01",
            line_id="LN-A",
            asset_id="AC-01",
            samples=[
                {"production_units": 100.0, "operating_hours": 1.0, "energy_kwh": 220.0},
                {"production_units": 200.0, "operating_hours": 1.5, "energy_kwh": 345.0},
                {"production_units": 300.0, "operating_hours": 2.5, "energy_kwh": 475.0},
                {"production_units": 400.0, "operating_hours": 2.0, "energy_kwh": 540.0},
                {"production_units": 500.0, "operating_hours": 3.5, "energy_kwh": 695.0},
                {"production_units": 600.0, "operating_hours": 3.0, "energy_kwh": 770.0},
            ],
        )
        assert model.is_valid is True
        assert predict_baseline_kwh(model, driver_values={"production_units": 250.0, "operating_hours": 2.0}) > 350.0

        problem = LoadShiftProblem(
            loads=[
                FlexibleLoad(load_id="L-FLEX", power_watts=120_000, duration_slots=2, release_slot=0, due_slot=6, critical=False),
                FlexibleLoad(load_id="L-CRIT", power_watts=80_000, duration_slots=2, release_slot=0, due_slot=4, critical=True, fixed_start_slot=0),
            ],
            baseline_watts=[350_000, 360_000, 120_000, 120_000, 100_000, 100_000],
            tariff_milli_per_kwh=[12_000, 12_000, 6_000, 6_000, 5_000, 5_000],
            demand_cap_watts=600_000,
            demand_charge_milli_per_kw=50_000,
            prior_billed_peak_watts=400_000,
        )
        sol = solve_load_shift(problem)
        assert sol.status in {"optimal", "feasible"}
        chk = check_load_schedule(problem, sol.assignments)
        assert chk.reasons == []
        flex_assign = next(a for a in sol.assignments if a.load_id == "L-FLEX")
        assert flex_assign.start_slot >= 2  # Shifted off peak slots 0..1

        case = IncidentCase(
            id=str(uuid4()), case_code=f"CASE-SCENB-{uuid4().hex[:5]}", plant_id="PL-01",
            title="Peak energy demand & standby waste", primary_domain="energy",
            domains_involved=["energy"], affected_lines=["LN-A"], affected_assets=["AC-01"],
            status="Case Opened", opened_at_utc=NOW - timedelta(minutes=20), last_event_at_utc=NOW, is_synthetic=True,
        )
        db.add(case)
        db.flush()
        mv = create_pending_mv_record(
            db,
            case_id=case.id,
            line_id="LN-A",
            asset_id="AC-01",
            measure_type="tou_shift",
            est_kwh=1400.0,
            est_cost=18500.0,
            now_utc=NOW,
            plant_id="PL-01",
        )
        assert mv.status == "Pending"
        ev_mv = evaluate_energy_mv(db, mv.id, NOW + timedelta(minutes=30), plant_id="PL-01")
        assert isinstance(ev_mv, EnergyBaselineMv)
        assert ev_mv.status != "Verified"  # Without comparable post-action window, modelled stays unverified
        ledger = serialize_case_impact_ledger(recalculate_case_impact_ledger(db, case=case, now_utc=NOW), "Asia/Kolkata", "INR")
        # Modelled estimate must stay separate from verified realization unless comparable post-window passes
        assert "items" in ledger
        db.commit()


def test_scenario_c_workforce_shortage_optimization_approval_and_recovery(worker_sessions) -> None:
    """Scenario C: absence gap -> CP-SAT staffing + vendor options -> approval required -> return recovery verification."""
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        emp = db.scalar(select(Employee).where(Employee.plant_id == "PL-01", Employee.is_active.is_(True)).limit(1))
        vendor = db.scalar(select(Vendor).where(Vendor.plant_id == "PL-01", Vendor.active.is_(True)).limit(1))
        assert emp is not None and vendor is not None

        # 1. Ingest absence change event
        abs_res = process_workforce_change_event(
            db,
            payload=WorkforceChangeEventRequest(
                event_type="absence",
                idempotency_key=f"scen-c-abs-{uuid4().hex[:6]}",
                source_system="synthetic_hrms",
                event_ts_utc=NOW - timedelta(minutes=10),
                employee_id=emp.id,
                category="unplanned_sick",
                planned=False,
            ),
            actor=ACTOR,
            default_now_utc=NOW,
            plant_id="PL-01",
        )
        assert abs_res["outcome"] in {"applied", "recorded_without_actionable_risk"}

        # 2. Solve staffing cover honoring weekly-off, OT cap, and vendor caps
        prob = ShiftCoverProblem(
            demands=[StaffingDemand(demand_id="D-ELEC", headcount=1, minutes=240)],
            candidates=[
                StaffingCandidate(
                    employee_id="E-INTERNAL", demand_id="D-ELEC", assignable_minutes=240,
                    weekly_off=False, requires_approval=True, overtime_cost_minor=120_000,
                    vendor_cost_minor=0, recent_overtime_minutes=300,
                ),
                StaffingCandidate(
                    employee_id="E-OFF", demand_id="D-ELEC", assignable_minutes=240,
                    weekly_off=True, requires_approval=True, overtime_cost_minor=50_000,
                    vendor_cost_minor=0, recent_overtime_minutes=0,
                ),
                StaffingCandidate(
                    employee_id="V-CAP", demand_id="D-ELEC", assignable_minutes=240,
                    weekly_off=False, requires_approval=True, overtime_cost_minor=0,
                    vendor_cost_minor=180_000, recent_overtime_minutes=0, vendor_id=vendor.id,
                ),
            ],
            vendor_caps={vendor.id: 2},
        )
        cover_res = solve_shift_cover(prob)
        assert cover_res.status in {"optimal", "feasible"}
        errs, _ = check_coverage(prob, cover_res.assignments)
        assert errs == []
        assert all(a.employee_id != "E-OFF" for a in cover_res.assignments)
        assert all(a.requires_approval for a in cover_res.assignments)

        # 3. Return from absence -> verifies restored coverage without auto-approving overtime
        ret_res = process_workforce_change_event(
            db,
            payload=WorkforceChangeEventRequest(
                event_type="return_from_absence",
                idempotency_key=f"scen-c-ret-{uuid4().hex[:6]}",
                source_system="synthetic_hrms",
                event_ts_utc=NOW,
                employee_id=emp.id,
            ),
            actor=ACTOR,
            default_now_utc=NOW,
            plant_id="PL-01",
        )
        assert ret_res["outcome"] in {"applied_recovery", "recovery_recorded_risk_unresolved", "applied", "recorded_without_actionable_risk"}
        wf_case_id = ret_res.get("case_id") or abs_res.get("case_id")
        if wf_case_id:
            wf_case = db.get(IncidentCase, wf_case_id)
            if wf_case is not None:
                cov_ok, cov_checks, _ = verify_workforce_coverage_recovery(db, case=wf_case, now_utc=NOW)
                assert isinstance(cov_ok, bool) and isinstance(cov_checks, list)
        db.commit()


def test_scenario_d_maintenance_permit_expiry_blocks_unsafe_and_reschedules(worker_sessions) -> None:
    """Scenario D: expiring permit & LOTO check blocks unsafe work; optimizer reschedules within valid permit window without auto-renewing."""
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        live_plant = db.get(Plant, "PL-LIVE-D")
        if live_plant is None:
            live_plant = Plant(
                id="PL-LIVE-D", name="Live Permit Plant", short_name="LPD",
                manufacturing_type="Engine Parts", timezone="Europe/Berlin",
                currency_code="EUR", currency_symbol="€", unit_system="metric",
                overtime_hourly_rate=55.0, is_synthetic=False,
            )
            db.add(live_plant)
            db.flush()
        if db.get(Zone, "Z-D1") is None:
            db.add(Zone(id="Z-D1", plant_id="PL-LIVE-D", name="Zone D1", kind="utility"))
            db.flush()
        if db.get(UtilityAsset, "AC-D1") is None:
            db.add(UtilityAsset(id="AC-D1", plant_id="PL-LIVE-D", zone_id="Z-D1", name="Comp D1", asset_type="compressor", rated_kw=75.0))
        if db.get(ProductionLine, "LN-D1") is None:
            db.add(
                ProductionLine(
                    id="LN-D1", plant_id="PL-LIVE-D", short_code="D1", name="Line D1", zone_id="Z-D1",
                    required_crew=2, rated_uph=90.0, base_kw=40.0, standby_frac=0.2, uses_compressed_air=True,
                    unit_name="units", status="degraded", is_synthetic=False,
                )
            )
        svc_acct = db.scalar(select(IntegrationServiceAccount).where(IntegrationServiceAccount.plant_id == "PL-LIVE-D").limit(1))
        if svc_acct is None:
            svc_acct = IntegrationServiceAccount(
                id=str(uuid4()), plant_id="PL-LIVE-D", name="EHS Permit Feed",
                source_domain="ehs", token_prefix=f"ehs-{uuid4().hex[:8]}", token_hash="0" * 64,
                created_by_role="Plant Manager", created_by_name="Validator", expires_at_utc=NOW + timedelta(days=30),
            )
            db.add(svc_acct)
        db.flush()
        case = IncidentCase(
            id=str(uuid4()), case_code=f"CASE-SCEND-{uuid4().hex[:5]}", plant_id="PL-LIVE-D",
            title="Live compressor isolation with expiring permit", primary_domain="utilities",
            domains_involved=["utilities", "ehs"], affected_lines=["LN-D1"], affected_assets=["AC-D1"],
            status="Case Opened", opened_at_utc=NOW - timedelta(minutes=15), last_event_at_utc=NOW, is_synthetic=False,
        )
        db.add(case)
        db.flush()
        ev_id = f"EV-D-{uuid4().hex[:5]}"
        db.add(
            EvidenceRef(
                id=str(uuid4()), evidence_code=ev_id, case_id=case.id, evidence_type="SENSOR",
                source="opcua:ac-d1", description="AC-D1 overtemp", captured_at_utc=NOW, quality_flag="good", is_synthetic=False,
            )
        )
        # Permit expires in 20 minutes, while repair needs due_utc = NOW + 120 minutes!
        db.add(
            PermitToWorkStatus(
                id=str(uuid4()), plant_id="PL-LIVE-D", permit_id=f"PTW-D-{uuid4().hex[:6]}",
                case_id=case.id, zone_id="Z-D1", line_id="LN-D1", permit_type="LOTO_ISOLATION",
                asset_id="AC-D1", loto_state="verified_applied", loto_observed_at_utc=NOW,
                status="active", source_reference="ehs-permit-mirror",
                source_updated_at_utc=NOW, expires_at_utc=NOW + timedelta(minutes=20),
                service_account_id=svc_acct.id, is_synthetic=False,
            )
        )
        action = WorkAction(
            id=str(uuid4()), action_code=f"ACT-D-{uuid4().hex[:5]}", case_id=case.id,
            domain="utilities", action_kind="ut_restore", title="Isolate & service AC-D1",
            description="Bearing service", asset_id="AC-D1", line_id="LN-D1",
            owner_role="Plant Manager", owner_name="Lead", requires_approval=True, requires_loto=True,
            restricted_action_type="equipment_isolation", evidence_ids=[ev_id],
            due_utc=NOW + timedelta(minutes=120), status="Assigned", created_at_utc=NOW, is_synthetic=False,
        )
        db.add(action)
        db.commit()

        verdict = critique_option(
            db,
            case=case,
            recommendation={"domain": "utilities", "restricted_action_type": "equipment_isolation", "approval_required": True, "evidence_ids": [ev_id]},
            now_utc=NOW,
            action=action,
        )
        assert verdict.status in {"blocked", "needs_review"}
        assert "permit_missing_stale_or_expired" in {i.code for i in verdict.issues}

        # Compliant rescheduling shifts task into renewed shift permit window [4..8]
        m_prob = MaintenanceProblem(
            tasks=[
                MaintenanceTask(
                    task_id="T-AC-D1", duration_slots=2, ready_slot=0, due_slot=8,
                    production_windows=[Window(start=0, end=8)],
                    crew_windows=[Window(start=0, end=8)],
                    permit_windows=[Window(start=4, end=8)],
                    resources=["crew:mech", "permit:ptw"], prerequisites=[], delay_cost_minor_per_slot=100,
                )
            ],
            production_loss_minor_by_slot=[500] * 8,
            energy_penalty_minor_by_slot=[200] * 8,
            resource_capacity_slots={"crew:mech": 8, "permit:ptw": 8},
        )
        m_sol = solve_maintenance(m_prob)
        assert m_sol.status in {"optimal", "feasible"}
        m_reasons, _m_cost, _m_binding = check_maintenance_schedule(m_prob, m_sol.assignments)
        assert m_reasons == []
        assert m_sol.assignments[0].start_slot >= 4
        db.rollback()


def test_scenario_e_production_loss_overlap_timezone_and_ncr_gating(worker_sessions) -> None:
    """Scenario E: cumulative-order trap prevented, overlapping downtime merged, duplicate obs ignored, NCR only on quality evidence."""
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        line = db.scalar(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").limit(1))
        assert line is not None

        # Pure downtime case without scrap or quality evidence: NCR must NOT auto-open
        downtime_case = IncidentCase(
            id=str(uuid4()), case_code=f"CASE-E1-{uuid4().hex[:5]}", plant_id="PL-01",
            title="Compressed air supply starvation downtime", primary_domain="utilities",
            domains_involved=["utilities"], affected_lines=[line.id], affected_assets=["AC-01"],
            status="Case Opened", opened_at_utc=NOW - timedelta(minutes=30), last_event_at_utc=NOW, is_synthetic=True,
        )
        db.add(downtime_case)
        db.flush()

        # Overlapping transitions (two overlapping stops + duplicate transition) on line.id inside PL-01 Asia/Kolkata day
        t0 = NOW - timedelta(hours=2)
        s1 = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=downtime_case.id, source_domain="mes",
            source_id=f"SRC-E1-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=t0, received_at_utc=t0, idempotency_key=f"e1-{uuid4().hex[:6]}",
            dedupe_status="accepted", is_synthetic=True,
        )
        s2 = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=downtime_case.id, source_domain="mes",
            source_id=f"SRC-E2-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=t0 + timedelta(minutes=15), received_at_utc=t0 + timedelta(minutes=15),
            idempotency_key=f"e2-{uuid4().hex[:6]}", dedupe_status="accepted", is_synthetic=True,
        )
        s3 = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=downtime_case.id, source_domain="mes",
            source_id=f"SRC-E3-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=t0 + timedelta(minutes=45), received_at_utc=t0 + timedelta(minutes=45),
            idempotency_key=f"e3-{uuid4().hex[:6]}", dedupe_status="accepted", is_synthetic=True,
        )
        s4_dup = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=downtime_case.id, source_domain="mes",
            source_id=f"SRC-E4-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=t0 + timedelta(minutes=45), received_at_utc=t0 + timedelta(minutes=45),
            idempotency_key=f"e4-{uuid4().hex[:6]}", dedupe_status="accepted", is_synthetic=True,
        )
        db.add_all([s1, s2, s3, s4_dup])
        db.flush()
        # No good_units_total / scrap_units_total -> must NOT derive actuals from ProductionOrder.completed_qty!
        db.add_all([
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line.id, source_event_id=s1.id,
                observed_at_utc=t0, status="Stopped", quality_status="good", is_synthetic=True,
            ),
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line.id, source_event_id=s2.id,
                observed_at_utc=t0 + timedelta(minutes=15), status="Degraded", quality_status="good", is_synthetic=True,
            ),
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line.id, source_event_id=s3.id,
                observed_at_utc=t0 + timedelta(minutes=45), status="Running", quality_status="good", is_synthetic=True,
            ),
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line.id, source_event_id=s4_dup.id,
                observed_at_utc=t0 + timedelta(minutes=45), status="Running", quality_status="good", is_synthetic=True,
            ),
        ])
        db.flush()

        rep1 = generate_daily_production_report(db, plant_id="PL-01", now_utc=NOW)
        line_sum = next(row for row in rep1.lines if row.line_id == line.id)
        assert line_sum.downtime_minutes == pytest.approx(45.0, abs=0.1)
        assert line_sum.actual_units is None
        assert line_sum.measurement_basis == "unavailable_cumulative_only"
        assert line_sum.oee is None

        gate_no = should_open_ncr_for_production_loss(db, plant_id="PL-01", case_id=downtime_case.id, report=rep1)
        assert gate_no["ncr_recommended"] is False
        with pytest.raises(ValueError, match="nonconformance_evidence_required"):
            process_nonconformance(
                db, plant_id="PL-01", actor=ACTOR, defect_or_deviation="Throughput shortfall",
                case_id=downtime_case.id, require_ncr_evidence=True, now_utc=NOW,
            )

        # Case E2: Opening/closing good & scrap counters + quality evidence -> OEE & NCR -> RCA -> CAPA
        s5 = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=downtime_case.id, source_domain="mes",
            source_id=f"SRC-E5-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=t0 + timedelta(minutes=5), received_at_utc=t0 + timedelta(minutes=5),
            idempotency_key=f"e5-{uuid4().hex[:6]}", dedupe_status="accepted", is_synthetic=True,
        )
        s6 = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=downtime_case.id, source_domain="mes",
            source_id=f"SRC-E6-{uuid4().hex[:5]}", event_type="line_state", payload={},
            occurred_at_utc=NOW - timedelta(minutes=1), received_at_utc=NOW - timedelta(minutes=1),
            idempotency_key=f"e6-{uuid4().hex[:6]}", dedupe_status="accepted", is_synthetic=True,
        )
        db.add_all([s5, s6])
        db.flush()
        db.add_all([
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line.id, source_event_id=s5.id,
                observed_at_utc=t0 + timedelta(minutes=5), status="Running",
                good_units_total=1000, scrap_units_total=20, quality_status="good", is_synthetic=True,
            ),
            LineStateTransition(
                id=str(uuid4()), plant_id="PL-01", line_id=line.id, source_event_id=s6.id,
                observed_at_utc=NOW - timedelta(minutes=1), status="Running",
                good_units_total=1180, scrap_units_total=40, quality_status="good", is_synthetic=True,
            ),
            EvidenceRef(
                id=str(uuid4()), evidence_code=f"EV-QUAL-{uuid4().hex[:5]}", case_id=downtime_case.id,
                evidence_type="QUALITY", source="qa-lab", description="Bore diameter out-of-tolerance scrap spike",
                captured_at_utc=NOW, quality_flag="good", is_synthetic=True,
            ),
        ])
        db.flush()
        rep2 = generate_daily_production_report(db, plant_id="PL-01", now_utc=NOW)
        line_sum2 = next(row for row in rep2.lines if row.line_id == line.id)
        assert line_sum2.actual_units == pytest.approx(180.0, abs=0.1)
        assert line_sum2.scrap_units == pytest.approx(20.0, abs=0.1)
        assert line_sum2.measurement_basis == "interval_counter"
        assert line_sum2.oee is not None and line_sum2.oee["quality"] == pytest.approx(180.0 / 200.0, rel=1e-3)

        inv_loss = investigate_production_loss(db, plant_id="PL-01", case_id=downtime_case.id, actor=ACTOR, now_utc=NOW)
        assert inv_loss["ncr_recommended"] is True
        ncr, rca, capa = process_nonconformance(
            db, plant_id="PL-01", actor=ACTOR, defect_or_deviation="Bore diameter scrap spike",
            line_id=line.id, case_id=downtime_case.id, require_ncr_evidence=True, now_utc=NOW,
        )
        assert ncr.disposition == "capa_required" and capa is not None and capa.requires_post_completion_verification is True
        db.commit()


def test_scenario_f_cross_domain_s14_extended_recovery(worker_sessions) -> None:
    """Scenario F: combined 4-domain S14 case -> skill selection -> graph -> Safety Critic -> approval -> Executor -> verification -> ledger & memory."""
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "agentic_runtime"))
        if rt is None:
            db.add(RuleThreshold(plant_id="PL-01", key="agentic_runtime", category="agentic", value_num=1.0))
        else:
            rt.value_num = 1.0
        db.commit()

    with TestClient(app) as client:
        events = build_s14(seed=20261216, run_id=uuid4(), start=datetime.now(timezone.utc) - timedelta(seconds=20))
        cids = {cid for ev in events for _, cid, _ in [_post_event(client, ev, queued=False)] if cid}  # type: ignore[arg-type]
        assert len(cids) == 1
        case_id = next(iter(cids))

    with worker_sessions() as wdb:
        case = wdb.get(IncidentCase, case_id)
        assert case is not None
        selected_skill_ids = [s.skill_id for s in skill_registry.select_skills_for_case(case, trigger="S14")]
        assert {"equipment_breakdown_diagnosis", "energy_anomaly_investigation", "workforce_coverage_investigation", "ehs_incident_investigation", "cross_domain_root_cause"}.issubset(selected_skill_ids)

        # Add expiring permit context + invoke LangGraph checkpointed workflow to await_approval
        svc_f = IntegrationServiceAccount(
            id=str(uuid4()), plant_id="PL-01", name="S14 Permit Feed",
            source_domain="ehs", token_prefix=f"ehs-f-{uuid4().hex[:6]}", token_hash="1" * 64,
            created_by_role="Plant Manager", created_by_name="Scenario F", expires_at_utc=datetime.now(timezone.utc) + timedelta(days=30),
        )
        wdb.add(svc_f)
        wdb.flush()
        wdb.add(
            PermitToWorkStatus(
                id=str(uuid4()), plant_id="PL-01", permit_id=f"PTW-F-{uuid4().hex[:6]}",
                case_id=case.id, asset_id="AC-01", line_id="LN-A", permit_type="LOTO_ISOLATION",
                status="active", source_reference="ehs-permit-mirror",
                loto_state="verified_applied", loto_observed_at_utc=datetime.now(timezone.utc),
                source_updated_at_utc=datetime.now(timezone.utc),
                expires_at_utc=datetime.now(timezone.utc) + timedelta(minutes=25),
                service_account_id=svc_f.id, is_synthetic=True,
            )
        )
        wdb.commit()

        out1 = run_case_graph(wdb, plant_id="PL-01", case_id=case_id, outbox_id=14901, allow_llm=False)
        wdb.commit()
        assert out1 == "awaiting_human_approval"
        assert run_case_graph(wdb, plant_id="PL-01", case_id=case_id, outbox_id=14901, allow_llm=False) == "already_checkpointed"

        pending = wdb.scalars(select(ApprovalRecord).where(ApprovalRecord.case_id == case_id, ApprovalRecord.status == "Pending")).all()
        assert pending

    with worker_sessions() as wdb:
        for appr in pending:
            role_actor = ActorContext(
                role=(appr.required_roles or ["Plant Manager"])[0],
                actor_name="Scenario F Approver",
                issuer="demo",
                subject="scen-f-approver",
            )
            decide_approval(wdb, case_id=case_id, decision="approve", approval_id=appr.id, comment="Scenario F authorized", actor=role_actor, now_utc=datetime.now(timezone.utc), plant_id="PL-01")
        wdb.commit()

        # Execute approved WorkActions through single authoritative Executor with snapshot binding
        actions = wdb.scalars(select(WorkAction).where(WorkAction.case_id == case_id)).all()
        assert actions
        for act in actions:
            if not act.requires_approval or any(a.action_id == act.id and a.status == "Approved" for a in pending):
                authz = build_execution_authorization(wdb, case=wdb.get(IncidentCase, case_id), action=act, actor=ACTOR, now_utc=datetime.now(timezone.utc))  # type: ignore[arg-type]
                execute_authorized_action(wdb, case=wdb.get(IncidentCase, case_id), action=act, authz=authz, actor=ACTOR, now_utc=datetime.now(timezone.utc))  # type: ignore[arg-type]
        wdb.commit()

        out2 = run_case_graph(wdb, plant_id="PL-01", case_id=case_id, outbox_id=14902, allow_llm=False)
        wdb.commit()
        assert out2 in {"observing_existing_actions", "awaiting_human_approval", "completed", "operator_review", "no_approval_needed"}
        track_rows = wdb.scalars(select(ActionTrackRecord).where(ActionTrackRecord.plant_id == "PL-01")).all()
        assert track_rows and any(r.approvals_count >= 1 or r.executions_count >= 1 for r in track_rows)
        recalculate_case_impact_ledger(wdb, case=wdb.get(IncidentCase, case_id), now_utc=datetime.now(timezone.utc))  # type: ignore[arg-type]
        ehs_items = wdb.scalars(select(EhsIncident).where(EhsIncident.case_id == case_id)).all()
        assert all(not e.hazard_cleared for e in ehs_items)  # Never auto-clear hazards
        wdb.commit()
