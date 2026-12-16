"""WP-02 validation suite for genuine Domo multi-step tool calling, deadlines, validation, and fallback."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from app.agentic.case_graph import run_case_graph
from app.agentic.investigator import (
    compute_case_version_token,
    perform_detached_investigation,
    select_investigation_tool_plan,
)
from app.core.config import get_settings
from app.llm.gateway import llm_gateway
from app.llm.providers.domo import DomoChatResponse, domo_provider
from app.models import (
    AgentFinding,
    AgentRunStep,
    EvidenceRef,
    IncidentCase,
    ProductionLine,
    RuleThreshold,
    SourceEvent,
)
from app.seed.seeder import reset_runtime_state, seed_plant_data

NOW = datetime.now(timezone.utc) - timedelta(minutes=2)


def _ensure_freshness_threshold(db, plant_id: str = "PL-01") -> None:
    existing = db.scalar(
        select(RuleThreshold).where(
            RuleThreshold.plant_id == plant_id,
            RuleThreshold.key == "recovery_rank_max_evidence_age_seconds",
        )
    )
    if existing is None:
        db.add(
            RuleThreshold(
                plant_id=plant_id,
                key="recovery_rank_max_evidence_age_seconds",
                category="coordinator",
                value_num=1800.0,
                unit="seconds",
                description="WP-02 configured evidence freshness age limit",
            )
        )
        db.flush()


def _create_case_with_evidence(
    db,
    *,
    plant_id: str = "PL-01",
    domain: str = "workforce",
    title: str = "WP-02 validation case",
    assets: list[str] | None = None,
    lines: list[str] | None = None,
    evidence_type: str = "ROSTER",
    finding_types: list[str] | None = None,
) -> tuple[str, str]:
    _ensure_freshness_threshold(db, plant_id=plant_id)
    ev_code = f"EV-WP02-{uuid4().hex[:6]}"
    case = IncidentCase(
        id=str(uuid4()),
        case_code=f"CASE-WP02-{uuid4().hex[:6]}",
        plant_id=plant_id,
        title=title,
        primary_domain=domain,
        domains_involved=[domain],
        affected_lines=lines or [],
        affected_assets=assets or [],
        status="Case Opened",
        opened_at_utc=NOW - timedelta(minutes=15),
        last_event_at_utc=NOW,
        is_synthetic=True,
    )
    db.add(case)
    db.flush()
    db.add(
        EvidenceRef(
            id=str(uuid4()),
            evidence_code=ev_code,
            case_id=case.id,
            evidence_type=evidence_type,
            source="synthesizer:stream-a",
            description=f"{title} observation",
            captured_at_utc=NOW - timedelta(minutes=1),
            quality_flag="good",
            is_synthetic=True,
        )
    )
    for idx, ftype in enumerate(finding_types or ()):
        db.add(
            AgentFinding(
                id=str(uuid4()),
                case_id=case.id,
                domain=domain,
                finding_type=ftype,
                title=f"Finding {ftype}",
                summary=f"Finding {ftype}",
                severity="High",
                confidence=0.82,
                evidence_ids=[ev_code],
                metrics={"index": idx},
                is_deterministic=True,
                created_at_utc=NOW - timedelta(minutes=1),
            )
        )
    db.commit()
    return case.id, ev_code


def test_wp02_different_evidence_produces_different_tool_choices(worker_sessions) -> None:
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        db.execute(text("DELETE FROM llm_budget_windows WHERE plant_id = 'PL-01' AND is_synthetic IS TRUE"))
        line = db.scalar(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").limit(1))
        assert line is not None
        wf_id, _ = _create_case_with_evidence(
            db, domain="workforce", lines=[line.id], evidence_type="ROSTER", finding_types=["WORKFORCE_ABSENCE_CORRELATED"]
        )
        en_id, _ = _create_case_with_evidence(
            db, domain="energy", assets=["AC-01"], lines=[line.id], evidence_type="METER", finding_types=["ENERGY_PEAK_RISK_OPENED"]
        )
        ehs_id, _ = _create_case_with_evidence(
            db, domain="ehs", lines=[line.id], evidence_type="EHS_REPORT", finding_types=["HUMAN_REPORTED_EHS"]
        )
        wf_plan = [name for name, _ in select_investigation_tool_plan(db, plant_id="PL-01", case=db.get(IncidentCase, wf_id))]
        en_plan = [name for name, _ in select_investigation_tool_plan(db, plant_id="PL-01", case=db.get(IncidentCase, en_id))]
        ehs_plan = [name for name, _ in select_investigation_tool_plan(db, plant_id="PL-01", case=db.get(IncidentCase, ehs_id))]

        assert "get_roster_coverage" in wf_plan
        assert "get_tariff_window" in en_plan and "get_roster_coverage" not in en_plan
        assert "get_permits" in ehs_plan


def test_wp02_genuine_domo_iterative_tool_loop_validation_and_persistence(worker_sessions, monkeypatch) -> None:
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        db.execute(text("DELETE FROM llm_budget_windows WHERE plant_id = 'PL-01' AND is_synthetic IS TRUE"))
        line = db.scalar(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").limit(1))
        assert line is not None
        case_id, ev_code = _create_case_with_evidence(
            db,
            domain="workforce",
            lines=[line.id],
            evidence_type="ROSTER",
            finding_types=["WORKFORCE_ABSENCE_CORRELATED"],
        )

    settings = get_settings()
    monkeypatch.setattr(type(settings), "domo_configured", property(lambda _self: True))
    monkeypatch.setattr(settings, "domo_use_chat_messages", True)
    monkeypatch.setattr(settings, "domo_case_daily_token_budget", 200000)

    chat_calls: list[dict[str, object]] = []

    def _mock_domo_http_chat(*, messages, system_prompt="", tools=None, fallback_text="", deadline_mono=None):
        chat_calls.append({"messages": messages, "tools": tools, "deadline_mono": deadline_mono})
        # Round 1 tool proposal (valid, disallowed, cross-tenant, duplicate, invalid-arg)
        if tools and (len(chat_calls) % 3) == 1:
            return DomoChatResponse(
                content="Need tariff and asset context",
                tool_calls=[
                    {"id": "tc-1", "name": "get_tariff_window", "input": {"start_hour": 6, "end_hour": 22}},
                    {"id": "tc-2", "name": "write_scada_coil", "input": {"bar": 7.0}},
                    {"id": "tc-3", "name": "get_asset_context", "input": {"plant_id": "PL-02", "asset_id": "AC-01"}},
                    {"id": "tc-4", "name": "get_tariff_window", "input": {"start_hour": 6, "end_hour": 22}},
                    {"id": "tc-5", "name": "query_telemetry", "input": {"unexpected_flag": True}},
                ],
                usage={"input_tokens": 110, "output_tokens": 25},
                model_id="domo.domo_ai.domogpt-large-v2.2:anthropic",
                latency_ms=42.0,
                fallback_used=False,
            )
        # Round 2 follow-up based on ingested round-1 tool results
        if tools and (len(chat_calls) % 3) == 2:
            return DomoChatResponse(
                content="Check permits after tariff window",
                tool_calls=[{"id": "tc-6", "name": "get_permits", "input": {"zone_id": "Z05"}}],
                usage={"input_tokens": 90, "output_tokens": 18},
                model_id="domo.domo_ai.domogpt-large-v2.2:anthropic",
                latency_ms=31.0,
                fallback_used=False,
            )
        # Round 3: final structured JSON investigation referencing ONLY real evidence
        import json

        payload = {
            "case_id": case_id,
            "plant_id": "PL-01",
            "is_synthetic": True,
            "hypotheses": [
                {
                    "code": "staffing_coverage_gap",
                    "title": "Possible qualified-staff coverage gap",
                    "support_evidence_ids": [ev_code],
                    "contradicting_evidence_ids": [],
                    "suggested_checks": ["Confirm current staffing demand and certifications."],
                    "falsifiers": ["Fresh roster proves every required slot has qualified coverage."],
                    "confidence_basis": f"Grounded strictly in evidence {ev_code}.",
                }
            ],
            "citations": [
                {
                    "evidence_id": ev_code,
                    "evidence_type": "ROSTER",
                    "captured_at_utc": (NOW - timedelta(minutes=1)).isoformat(),
                    "freshness": "current",
                    "quality": "good",
                }
            ],
            "procedure_references": [],
            "related_records": [],
            "missing_evidence": [],
            "confirmed_observations": [f"Validated {ev_code} alongside tariff and permit tools."],
            "alternative_explanations": ["Adjacent shift handoff lag could mask available certified coverage."],
            "suggested_diagnostic_checks": ["Inspect active roster and expiring certificates."],
            "evidence_completeness": {
                "good_current_count": 1,
                "total_citations": 1,
                "completeness_ratio": 1.0,
                "calibrated_probability": False,
            },
            "investigation_limitations": [],
            "recommended_next_investigation_steps": ["Confirm coverage before routing overtime approval."],
            "tools_selected": [],
            "summary": f"Evidence {ev_code} confirms a staffing coverage gap investigated across tariff and permit context.",
            "confidence_basis": f"Corroborated by {ev_code}.",
            "fallback_used": False,
            "truncated": False,
        }
        return DomoChatResponse(
            content=json.dumps(payload),
            tool_calls=[],
            usage={"input_tokens": 200, "output_tokens": 95},
            model_id="domo.domo_ai.domogpt-large-v2.2:anthropic",
            latency_ms=55.0,
            fallback_used=False,
        )

    monkeypatch.setattr(domo_provider, "chat", _mock_domo_http_chat)

    with worker_sessions() as db:
        bind = db.get_bind()
        detached = perform_detached_investigation(bind, plant_id="PL-01", case_id=case_id, now_utc=NOW, allow_llm=True)
        rep = detached.report
        assert rep.provider_used == "domo_ai", f"reason={rep.fallback_reason}, lims={rep.investigation_limitations}"
        assert rep.fallback_used is False
        assert rep.fallback_reason is None
        assert rep.model_id == "domo.domo_ai.domogpt-large-v2.2:anthropic"
        assert rep.token_usage["input_tokens"] == 400
        assert rep.token_usage["output_tokens"] == 138
        assert rep.latency_ms > 0.0
        assert "get_tariff_window" in rep.tools_selected
        assert "get_permits" in rep.tools_selected
        assert "write_scada_coil" not in rep.tools_selected
        assert "invalid_tool_args:query_telemetry" in rep.missing_evidence
        assert len(rep.tools_selected) <= 8
        assert any(tr["tool"] == "get_tariff_window" for tr in rep.tool_results)
        assert rep.evidence_completeness.completeness_ratio == 1.0
        assert rep.evidence_completeness.calibrated_probability is False

        # Run graph and confirm persisted telemetry in AgentRunStep
        outcome = run_case_graph(db, plant_id="PL-01", case_id=case_id, outbox_id=99201, allow_llm=True)
        assert outcome in {"await_approval", "operator_review", "completed", "no_approval_needed"}
        db.commit()
        inv_step = db.scalar(
            select(AgentRunStep)
            .where(AgentRunStep.plant_id == "PL-01", AgentRunStep.case_id == case_id, AgentRunStep.node_name == "investigate")
            .order_by(AgentRunStep.id.desc())
            .limit(1)
        )
        assert inv_step is not None
        assert inv_step.details["provider_used"] == "domo_ai"
        assert inv_step.details["model_id"] == "domo.domo_ai.domogpt-large-v2.2:anthropic"
        assert "get_tariff_window" in inv_step.details["tools_selected"]


def test_wp02_deadline_timeout_unavailable_contradictory_and_stale_case(worker_sessions, monkeypatch) -> None:
    with worker_sessions() as db:
        seed_plant_data(db)
        reset_runtime_state(db, "PL-01")
        db.execute(text("DELETE FROM llm_budget_windows WHERE plant_id = 'PL-01' AND is_synthetic IS TRUE"))
        line = db.scalar(select(ProductionLine).where(ProductionLine.plant_id == "PL-01").limit(1))
        assert line is not None
        # Case with contradictory recovery evidence on same stream + unconfigured Domo -> deterministic fallback
        case_id, ev_code = _create_case_with_evidence(
            db,
            domain="utilities",
            assets=["AC-01"],
            lines=[line.id],
            evidence_type="SENSOR",
            finding_types=[],
        )
        s_open = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=case_id, source_domain="utilities", source_id="AC-01",
            asset_id="AC-01", event_type="pressure_drop", payload={}, occurred_at_utc=NOW - timedelta(minutes=8),
            received_at_utc=NOW - timedelta(minutes=8), idempotency_key=f"idem-open-{uuid4().hex[:6]}",
            dedupe_status="accepted", is_synthetic=True,
        )
        s_rec = SourceEvent(
            id=str(uuid4()), plant_id="PL-01", case_id=case_id, source_domain="utilities", source_id="AC-01",
            asset_id="AC-01", event_type="pressure_normal", payload={}, occurred_at_utc=NOW - timedelta(minutes=1),
            received_at_utc=NOW - timedelta(minutes=1), idempotency_key=f"idem-rec-{uuid4().hex[:6]}",
            dedupe_status="accepted", is_synthetic=True,
        )
        ev_contra = f"EV-CONTRA-{uuid4().hex[:5]}"
        db.add_all([
            s_open,
            s_rec,
            EvidenceRef(
                id=str(uuid4()), evidence_code=ev_contra, case_id=case_id, evidence_type="SENSOR",
                source="synthesizer:stream-a", description="Recovery observed on same stream",
                captured_at_utc=NOW, quality_flag="good", is_synthetic=True,
            ),
            AgentFinding(
                id=str(uuid4()), case_id=case_id, domain="utilities", finding_type="EQUIPMENT_ANOMALY_OPENED",
                title="Equipment anomaly opened", summary="Compressor pressure excursion",
                severity="High", confidence=0.85, evidence_ids=[ev_code],
                metrics={"source_event_id": s_open.id}, is_deterministic=True, created_at_utc=NOW - timedelta(minutes=8),
            ),
            AgentFinding(
                id=str(uuid4()), case_id=case_id, domain="utilities", finding_type="EQUIPMENT_ANOMALY_RECOVERED",
                title="Equipment anomaly recovered", summary="Later normal observation",
                severity="Low", confidence=0.8, evidence_ids=[ev_contra],
                metrics={"source_event_id": s_rec.id}, is_deterministic=True, created_at_utc=NOW - timedelta(minutes=1),
            ),
        ])
        db.commit()

    # 1. Domo unconfigured -> must report deterministic_fallback, NEVER domo_ai
    with worker_sessions() as db:
        res_unconf = perform_detached_investigation(db.get_bind(), plant_id="PL-01", case_id=case_id, now_utc=NOW, allow_llm=True)
        assert res_unconf.report.provider_used == "deterministic_fallback"
        assert res_unconf.report.fallback_used is True
        assert res_unconf.report.fallback_reason is not None
        assert res_unconf.report.hypotheses, f"missing={res_unconf.report.missing_evidence}, citations={res_unconf.report.citations}"
        assert res_unconf.report.hypotheses[0].contradicting_evidence_ids

    # 2. Repair-step fallback/timeout MUST NOT falsely pass as domo_ai
    settings = get_settings()
    monkeypatch.setattr(type(settings), "domo_configured", property(lambda _self: True))
    monkeypatch.setattr(settings, "domo_use_chat_messages", True)
    monkeypatch.setattr(settings, "domo_case_daily_token_budget", 200000)

    calls = 0

    def _invalid_then_timeout_repair(*, tools=None, fallback_text="", **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return DomoChatResponse(content="not-valid-json", fallback_used=False, model_id="m1")
        return DomoChatResponse(content=fallback_text, fallback_used=True, failure_category="domo_timeout")

    monkeypatch.setattr(domo_provider, "chat", _invalid_then_timeout_repair)
    gw_res = llm_gateway.structured_json(
        schema=type(res_unconf.report),
        purpose="wp02_repair_fallback_check",
        tenant_id="PL-01",
        case_id=case_id,
        is_synthetic=True,
        system_prompt="test",
        evidence_context={},
        fallback_factory=lambda: res_unconf.report,
        deadline_mono=time.monotonic() + 2.0,
    )
    assert gw_res.fallback_used is True
    assert gw_res.provider_used == "deterministic_fallback"

    # 3. Tight deadline + httpx.TimeoutException skips retries/repair cleanly
    def _raise_timeout(**_kwargs):
        raise httpx.ReadTimeout("simulated read timeout")

    monkeypatch.setattr(llm_gateway, "structured_json", _raise_timeout)
    with worker_sessions() as db:
        res_to = perform_detached_investigation(
            db.get_bind(), plant_id="PL-01", case_id=case_id, now_utc=NOW, allow_llm=True, max_seconds=60.0
        )
        assert res_to.report.provider_used == "deterministic_fallback"
        assert res_to.report.fallback_used is True
        assert res_to.report.fallback_reason == "llm_synthesis_fallback:ReadTimeout"

        # 4. Stale case detection via compute_case_version_token + cross-tenant rejection
        tok1 = compute_case_version_token(db, plant_id="PL-01", case_id=case_id)
        db.add(
            EvidenceRef(
                id=str(uuid4()),
                evidence_code=f"EV-STALE-{uuid4().hex[:5]}",
                case_id=case_id,
                evidence_type="SENSOR",
                source="synthesizer:stream-a",
                description="Late change",
                captured_at_utc=NOW,
                quality_flag="good",
                is_synthetic=True,
            )
        )
        db.flush()
        tok2 = compute_case_version_token(db, plant_id="PL-01", case_id=case_id)
        assert tok1 != tok2
        with pytest.raises(ValueError):
            perform_detached_investigation(db.get_bind(), plant_id="PL-02", case_id=case_id, now_utc=NOW, allow_llm=False)
        db.rollback()
