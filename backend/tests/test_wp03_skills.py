"""WP-03 validation suite for all 19 registered manufacturing skills and typed contracts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select

from app.agentic.skills.registry import _WIRED_SERVICE_MAP, skill_registry
from app.core.security import ActorContext
from app.models import EvidenceRef, IncidentCase, Plant, ProductionLine
from app.schemas.contracts import (
    DailyProductionReportContract,
    NonconformanceReportContract,
)
from app.services.rca_capa import CapaDraft, CrossDomainRcaReport
from app.seed.seeder import reset_runtime_state, seed_plant_data

NOW = datetime.now(timezone.utc) - timedelta(minutes=2)


def test_wp03_all_19_skills_classify_and_execute_real_services(worker_sessions) -> None:
    actor = ActorContext(role="Plant Manager", actor_name="WP03 Validator", issuer="demo", subject="wp03-pm")
    all_skills = skill_registry.list_skills()
    assert len(all_skills) == 19
    assert {s.skill_id for s in all_skills} == set(_WIRED_SERVICE_MAP.keys())

    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        line = db.scalar(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").limit(1))
        assert line is not None
        case = IncidentCase(
            id=str(uuid4()),
            case_code=f"CASE-WP03-{uuid4().hex[:6]}",
            plant_id="PL-01",
            title="WP03 cross-domain skill validation",
            primary_domain="utilities",
            domains_involved=["utilities", "energy", "workforce", "ehs"],
            affected_lines=[line.id],
            affected_assets=["AC-01"],
            status="Case Opened",
            opened_at_utc=NOW - timedelta(minutes=10),
            last_event_at_utc=NOW,
            is_synthetic=True,
        )
        db.add(case)
        db.flush()
        db.add(
            EvidenceRef(
                id=str(uuid4()),
                evidence_code=f"EV-WP03-{uuid4().hex[:6]}",
                case_id=case.id,
                evidence_type="SENSOR",
                source="synthesizer:ac01",
                description="Compressor discharge pressure dip",
                captured_at_utc=NOW,
                quality_flag="good",
                is_synthetic=True,
            )
        )
        db.commit()

        classifications = skill_registry.classify_all_skills(
            db, plant_id="PL-01", actor=actor, case_id=case.id, now_utc=NOW
        )
        assert len(classifications) == 19
        assert all(c.classification == "executable" for c in classifications)

        # Verify blocked_by_missing_data for an unconfigured live plant
        live_plant = Plant(
            id="PL-LIVE-TEST",
            name="Unconfigured Live Plant",
            short_name="LIVE",
            manufacturing_type="Automotive Components",
            timezone="UTC",
            currency_code="EUR",
            currency_symbol="€",
            unit_system="metric",
            overtime_hourly_rate=50.0,
            is_synthetic=False,
        )
        if db.get(Plant, "PL-LIVE-TEST") is None:
            db.add(live_plant)
            db.flush()
        live_cls = skill_registry.classify_skill(
            db, skill_id="energy_savings_analysis", plant_id="PL-LIVE-TEST", actor=actor, now_utc=NOW
        )
        assert live_cls.classification == "blocked_by_missing_data"
        assert "case_id" in live_cls.missing_inputs

        # Execute EVERY single one of the 19 registered skills and assert non-generic service outputs
        for skill in all_skills:
            cid = case.id if "case_id" in skill.required_inputs else None
            res = skill_registry.execute_skill(
                db, skill_id=skill.skill_id, plant_id="PL-01", actor=actor, case_id=cid, now_utc=NOW
            )
            assert res.status == "succeeded", f"{skill.skill_id} failed: {res.prerequisites}"
            assert "advisory_procedure" not in res.output, f"{skill.skill_id} fell back to generic stub!"
            assert res.audit_event_id is not None

            if skill.skill_id == "daily_production_report":
                DailyProductionReportContract.model_validate(res.output, strict=False)
            elif skill.skill_id == "process_nonconformance":
                NonconformanceReportContract.model_validate(res.output["ncr"], strict=False)
                CrossDomainRcaReport.model_validate(res.output["rca"], strict=False)
                CapaDraft.model_validate(res.output["capa"], strict=False)
            elif skill.skill_id == "recovery_plan_generation":
                assert "ranked_options" in res.output and "ranker_version" in res.output
            elif skill.skill_id == "shift_handover":
                assert res.output["handover_code"].startswith("HO-")
            elif skill.skill_id == "energy_savings_analysis":
                assert "domain_context" in res.output
            elif skill.skill_id == "staffing_gap_investigation":
                assert "domain_context" in res.output
                assert "candidates" in res.output["domain_context"]
        db.rollback()
