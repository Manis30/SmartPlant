"""Registry, deterministic selection, prerequisite checks, and service dispatch for versioned manufacturing skills."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import VALID_ROLES, ActorContext
from app.core.time_utils import ensure_utc, utcnow
from app.models import AuditEvent, IncidentCase, Plant, TelemetryReading, TariffSchedule
from app.services.config_service import get_plant
from app.services.data_readiness import assess_plant_data_readiness


class ManufacturingSkill(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill_id: str
    name: str
    version: str
    domain: str
    description: str
    trigger_conditions: list[str]
    required_inputs: list[str]
    required_evidence: list[str]
    allowed_tools: list[str]
    applicable_plant_capabilities: list[str]
    execution_procedure: list[str]
    output_schema: str
    stop_conditions: list[str]
    fallback_behavior: str
    prompt_version: str | None = None
    evaluation_scenarios: list[str] = Field(default_factory=list)
    allowed_roles: list[str] = Field(
        default_factory=lambda: ["Plant Manager", "Workforce Coordinator", "Production Line Supervisor"]
    )


class SkillPrerequisiteReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill_id: str
    version: str
    plant_id: str
    ready: bool
    missing_inputs: list[str] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    permission_ok: bool = True
    notes: list[str] = Field(default_factory=list)


class SkillExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill_id: str
    version: str
    prompt_version: str | None = None
    plant_id: str
    case_id: str | None = None
    status: str  # succeeded | prerequisite_missing | blocked | fallback
    prerequisites: SkillPrerequisiteReport
    output: dict[str, Any] = Field(default_factory=dict)
    audit_event_id: int | None = None
    advisory_only: bool = True


SkillClassificationStatus = Literal[
    "executable",
    "partially_executable",
    "metadata_registration_only",
    "blocked_by_missing_data",
    "unsupported_in_current_environment",
]


class SkillClassificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill_id: str
    version: str
    domain: str
    classification: SkillClassificationStatus
    wired_service: str
    output_schema: str
    missing_inputs: list[str] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    permission_ok: bool = True
    notes: list[str] = Field(default_factory=list)


_WIRED_SERVICE_MAP: dict[str, str] = {
    "plant_onboarding": "data_readiness.assess_plant_data_readiness",
    "data_readiness_assessment": "data_readiness.assess_plant_data_readiness",
    "energy_anomaly_investigation": "investigator.investigate_case_bounded",
    "equipment_breakdown_diagnosis": "investigator.investigate_case_bounded",
    "workforce_coverage_investigation": "investigator.investigate_case_bounded",
    "ehs_incident_investigation": "investigator.investigate_case_bounded",
    "cross_domain_root_cause": "rca_capa.build_cross_domain_rca",
    "root_cause_capa": "rca_capa.generate_capa_draft",
    "recovery_plan_generation": "recovery_option_ranker.build_recovery_option_plan",
    "operational_whatif": "whatif_service.run_case_whatif_comparison",
    "recovery_verification": "recovery_coordinator.run_recovery_verification",
    "shift_handover": "recovery_coordinator.generate_shift_handover",
    "daily_plant_pulse": "proactive_workflows.generate_daily_brief",
    "weekly_operational_plan": "proactive_workflows.generate_weekly_plan",
    "daily_production_report": "production_reporting.generate_daily_production_report",
    "investigate_production_loss": "production_reporting.investigate_production_loss",
    "process_nonconformance": "ncr_workflow.process_nonconformance",
    "energy_savings_analysis": "energy_agent.compute_energy_overview+investigator.investigate_case_bounded",
    "staffing_gap_investigation": "workforce_agent.evaluate_workforce_candidates+investigator.investigate_case_bounded",
}


_ALL_ROLES = ["Plant Manager", "Workforce Coordinator", "Production Line Supervisor"]

_SKILLS: tuple[ManufacturingSkill, ...] = (
    ManufacturingSkill(
        skill_id="plant_onboarding",
        name="Plant Configuration & Source Onboarding Assessment",
        version="2.0.0",
        domain="platform",
        description="Assess plant configuration completeness, lines, meters, tariffs, thresholds, and connector posture.",
        trigger_conditions=["onboarding", "configuration_changed", "manual_review"],
        required_inputs=["plant_id"],
        required_evidence=["PLANT_CONFIG", "CONNECTOR_STATUS"],
        allowed_tools=["get_asset_context", "get_tariff_window", "search_knowledge"],
        applicable_plant_capabilities=["plant_configuration", "telemetry_ingestion"],
        execution_procedure=["Load plant metadata & connectors", "Verify thresholds & priority weights", "Report gaps"],
        output_schema="PlantDataReadinessReport",
        stop_conditions=["plant_not_found"],
        fallback_behavior="Return explicit missing configuration keys without defaulting live values.",
        prompt_version=None,
        evaluation_scenarios=["S15", "S17"],
        allowed_roles=["Plant Manager"],
    ),
    ManufacturingSkill(
        skill_id="data_readiness_assessment",
        name="Operational Data Readiness & Trustworthiness Check",
        version="2.0.0",
        domain="platform",
        description="Identify fresh, stale, degraded, and missing telemetry, production, workforce, and EHS sources.",
        trigger_conditions=["pre_detection", "pre_verification", "manual_review"],
        required_inputs=["plant_id"],
        required_evidence=["TELEMETRY_FRESHNESS", "PRODUCTION_STATE", "ROSTER_FRESHNESS", "EHS_PANEL_HEARTBEAT"],
        allowed_tools=["query_telemetry", "get_production_context", "get_roster_coverage", "get_permits"],
        applicable_plant_capabilities=["telemetry_ingestion", "production_context", "workforce_roster", "ehs_monitoring"],
        execution_procedure=["Evaluate sensor/line/roster/EHS staleness", "Emit capability degradation flags"],
        output_schema="PlantDataReadinessReport",
        stop_conditions=["plant_not_found"],
        fallback_behavior="Mark missing or stale capabilities degraded/blocked rather than assuming healthy state.",
        prompt_version=None,
        evaluation_scenarios=["S15"],
    ),
    ManufacturingSkill(
        skill_id="energy_anomaly_investigation",
        name="Energy Waste & Peak Demand Investigation",
        version="2.0.0",
        domain="energy",
        description="Investigate peak-demand risk, standby energy waste, and power-factor deviations with tariff context.",
        trigger_conditions=["case_opened:energy", "ENERGY_PEAK_RISK", "STANDBY_WASTE_DETECTED", "POWER_FACTOR_VIOLATION"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["METER", "SENSOR", "ORDER"],
        allowed_tools=["get_case", "query_telemetry", "get_tariff_window", "get_production_context", "search_knowledge"],
        applicable_plant_capabilities=["energy_metering", "tariff_schedule"],
        execution_procedure=["Gather meter & tariff bounds", "Build InvestigationReport", "Flag M&V window requirement"],
        output_schema="InvestigationReport",
        stop_conditions=["investigation_budget_exhausted", "case_closed"],
        fallback_behavior="Deterministic energy hypotheses with pending/unavailable M&V status on missing baseline.",
        prompt_version="investigator.energy.v2",
        evaluation_scenarios=["S01", "S02", "S03", "S04", "S18"],
    ),
    ManufacturingSkill(
        skill_id="equipment_breakdown_diagnosis",
        name="Equipment Deterioration & Utility Breakdown Diagnosis",
        version="2.0.0",
        domain="utilities",
        description="Diagnose compressor, chiller, leak, and asset failures using telemetry, history, dependencies, and SOPs.",
        trigger_conditions=["case_opened:utilities", "EQUIPMENT_ANOMALY", "COMPRESSED_AIR_LEAK", "UTILITY_ANOMALY"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["SENSOR"],
        allowed_tools=["get_case", "query_telemetry", "get_asset_context", "get_maintenance_history", "get_production_context", "search_knowledge", "list_similar_cases"],
        applicable_plant_capabilities=["telemetry_ingestion", "asset_dependency_map", "maintenance_history"],
        execution_procedure=["Inspect asset tags & upstream/downstream lines", "Retrieve maintenance history & SOPs", "Rank hypotheses"],
        output_schema="InvestigationReport",
        stop_conditions=["investigation_budget_exhausted", "stale_evidence_only"],
        fallback_behavior="Deterministic equipment fault hypotheses; maintenance isolation remains approval-gated.",
        prompt_version="investigator.utilities.v2",
        evaluation_scenarios=["S05", "S06", "S07", "S14", "S15"],
    ),
    ManufacturingSkill(
        skill_id="workforce_coverage_investigation",
        name="Qualified Staffing Coverage & Compliance Investigation",
        version="2.0.0",
        domain="workforce",
        description="Investigate staffing shortages, certification validity, overtime/rest limits, and vendor capacity.",
        trigger_conditions=["case_opened:workforce", "WORKFORCE_ABSENCE", "CERTIFICATION_EXPIRING", "COVERAGE_GAP"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["ROSTER"],
        allowed_tools=["get_case", "get_roster_coverage", "get_certifications", "get_production_context", "search_knowledge"],
        applicable_plant_capabilities=["workforce_roster", "certification_tracking"],
        execution_procedure=["Check shift coverage & eligible skills without demographics", "Check vendor caps & rest limits"],
        output_schema="InvestigationReport",
        stop_conditions=["investigation_budget_exhausted"],
        fallback_behavior="Deterministic roster gap list with human approval required for overtime/reassignment/vendor.",
        prompt_version="investigator.workforce.v2",
        evaluation_scenarios=["S11", "S12", "S13", "S14"],
        allowed_roles=["Plant Manager", "Workforce Coordinator"],
    ),
    ManufacturingSkill(
        skill_id="ehs_incident_investigation",
        name="EHS Incident & Hazard Permit Investigation",
        version="2.0.0",
        domain="ehs",
        description="Assess reported safety incidents, near misses, expiring permits, and fire-panel alerts cleanly.",
        trigger_conditions=["case_opened:ehs", "HUMAN_REPORTED_EHS", "EHS_PERMIT_EXPIRING", "FIRE_PANEL_FAULT"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["EHS_REPORT"],
        allowed_tools=["get_case", "get_permits", "get_certifications", "search_knowledge", "list_similar_cases"],
        applicable_plant_capabilities=["ehs_incidents", "permit_to_work"],
        execution_procedure=["Verify zone permits & safety rules", "Frame untrusted narrative strictly", "Require EHS clearance"],
        output_schema="InvestigationReport",
        stop_conditions=["investigation_budget_exhausted"],
        fallback_behavior="Preserve immediate escalation; never clear hazards automatically.",
        prompt_version="investigator.ehs.v2",
        evaluation_scenarios=["S08", "S09", "S10", "S16"],
    ),
    ManufacturingSkill(
        skill_id="cross_domain_root_cause",
        name="Cross-Domain Correlated Root-Cause Analysis",
        version="2.0.0",
        domain="cross_domain",
        description="Synthesize connected Equipment, Energy, Workforce, and EHS findings into one consolidated root-cause analysis.",
        trigger_conditions=["multi_domain_case", "case_updated", "S14"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["SENSOR", "ROSTER"],
        allowed_tools=["get_case", "query_telemetry", "get_asset_context", "get_production_context", "get_roster_coverage", "get_permits", "search_knowledge", "list_similar_cases"],
        applicable_plant_capabilities=["telemetry_ingestion", "asset_dependency_map", "workforce_roster"],
        execution_procedure=["Collect multi-domain evidence", "Correlate upstream cause vs downstream effects", "Rank hypotheses"],
        output_schema="InvestigationReport",
        stop_conditions=["investigation_budget_exhausted"],
        fallback_behavior="Deterministic cross-domain correlation summary with explicit missing-evidence gaps.",
        prompt_version="investigator.cross_domain.v2",
        evaluation_scenarios=["S14", "S18"],
    ),
    ManufacturingSkill(
        skill_id="root_cause_capa",
        name="Evidence-Grounded RCA & CAPA Draft Generation",
        version="2.0.0",
        domain="ehs",
        description="Draft structured CAPA recommendations tied to reviewed procedures and verified evidence.",
        trigger_conditions=["capa_requested", "ehs_followthrough"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["EHS_REPORT", "WORK_LOG"],
        allowed_tools=["get_case", "get_permits", "search_knowledge", "list_similar_cases"],
        applicable_plant_capabilities=["ehs_incidents"],
        execution_procedure=["Inspect existing case findings", "Generate advisory CAPA draft behind Safety Critic"],
        output_schema="ValidatedRecommendation",
        stop_conditions=["unreviewed_compliance_rule", "missing_evidence"],
        fallback_behavior="Return advisory draft requiring qualified EHS approval & post-CAPA reinspection.",
        prompt_version="capa.draft.v2",
        evaluation_scenarios=["S09", "S16"],
    ),
    ManufacturingSkill(
        skill_id="recovery_plan_generation",
        name="Multi-Option Recovery Plan Coordination & Ranking",
        version="2.0.0",
        domain="cross_domain",
        description="Propose, check against Safety Critic, and rank feasible cross-domain recovery plans.",
        trigger_conditions=["propose_plan", "case_updated"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["CASE_EVIDENCE"],
        allowed_tools=["get_case", "get_asset_context", "get_production_context", "get_tariff_window", "get_roster_coverage", "get_permits"],
        applicable_plant_capabilities=["recovery_ranking", "safety_critic"],
        execution_procedure=["Run domain proposers", "Enforce Safety Critic blocks", "Rank feasible options & hash plan"],
        output_schema="RankedRecoveryPlan",
        stop_conditions=["all_options_blocked", "case_closed"],
        fallback_behavior="Deterministic priority weights and explicit blocked reasons.",
        prompt_version=None,
        evaluation_scenarios=["S14", "S18"],
    ),
    ManufacturingSkill(
        skill_id="operational_whatif",
        name="Constraint-Based Operational What-If Comparison",
        version="2.0.0",
        domain="cross_domain",
        description="Compare load shifting, maintenance windows, and shift staffing alternatives without changing live state.",
        trigger_conditions=["whatif_requested", "optimization_scenario"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["TARIFF_OR_ROSTER_OR_PERMIT"],
        allowed_tools=["run_whatif", "get_tariff_window", "get_roster_coverage", "get_permits"],
        applicable_plant_capabilities=["ortools_optimization"],
        execution_procedure=["Delegate to CP-SAT solver + independent checker", "Label estimates strictly modelled"],
        output_schema="WhatIfComparisonResult",
        stop_conditions=["solver_infeasible", "solver_unavailable"],
        fallback_behavior="Return infeasible/unavailable status cleanly; never mutate live case or roster state.",
        prompt_version=None,
        evaluation_scenarios=["S01", "S11", "S14"],
    ),
    ManufacturingSkill(
        skill_id="recovery_verification",
        name="Equipment, Production, Workforce & Energy Verification",
        version="2.0.0",
        domain="cross_domain",
        description="Validate recovery windows and split equipment vs production vs energy M&V outcomes.",
        trigger_conditions=["action_completed", "recovery_window_check"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["SENSOR", "PRODUCTION_STATE"],
        allowed_tools=["get_case", "query_telemetry", "get_production_context"],
        applicable_plant_capabilities=["recovery_verification"],
        execution_procedure=["Invoke run_recovery_verification", "Reopen or escalate on failure", "Recalculate Impact Ledger"],
        output_schema="VerificationRecord",
        stop_conditions=["case_already_closed", "stale_evidence_only"],
        fallback_behavior="Mark verification Pending/Inconclusive when required fresh evidence is absent.",
        prompt_version=None,
        evaluation_scenarios=["S02", "S14", "S15"],
    ),
    ManufacturingSkill(
        skill_id="shift_handover",
        name="Plant-Local Structured Shift Handover Summary",
        version="2.0.0",
        domain="platform",
        description="Compile unresolved incidents, hazards, permits, approvals, and next verification times for shift transition.",
        trigger_conditions=["shift_end", "handover_requested"],
        required_inputs=["plant_id"],
        required_evidence=["CASE_STATE", "APPROVALS", "ACTIONS"],
        allowed_tools=["get_case", "get_roster_coverage", "get_permits"],
        applicable_plant_capabilities=["shift_handover"],
        execution_procedure=["Query open cases & pending approvals", "Bind plant-local timestamps", "Summarize deterministically"],
        output_schema="ShiftHandoverSnapshot",
        stop_conditions=["plant_not_found"],
        fallback_behavior="Deterministic tabular handover summary without LLM dependence.",
        prompt_version="handover.v2",
        evaluation_scenarios=["S14", "S18"],
    ),
    ManufacturingSkill(
        skill_id="daily_plant_pulse",
        name="Daily Plant Operational Intelligence Brief",
        version="2.0.0",
        domain="platform",
        description="Generate daily evidence-backed operational intelligence brief with readiness & risk highlights.",
        trigger_conditions=["daily_schedule", "brief_requested"],
        required_inputs=["plant_id"],
        required_evidence=["TARIFF_SCHEDULE", "WORKFORCE_ROSTER", "PERMIT_STATUS"],
        allowed_tools=["get_tariff_window", "get_roster_coverage", "get_permits", "get_certifications"],
        applicable_plant_capabilities=["proactive_workflows"],
        execution_procedure=["Acquire plant daily lock", "Invoke generate_daily_brief", "Persist idempotent snapshot"],
        output_schema="ProactiveBrief",
        stop_conditions=["plant_not_found"],
        fallback_behavior="Deterministic evidence summary guaranteed on Domo outage.",
        prompt_version="pulse.daily.v2",
        evaluation_scenarios=["S08", "S13", "S18"],
    ),
    ManufacturingSkill(
        skill_id="weekly_operational_plan",
        name="Constrained Weekly Operational Planning Brief",
        version="2.0.0",
        domain="platform",
        description="Compile weekly compliance obligations, tariff windows, open maintenance, and staffing baseline.",
        trigger_conditions=["weekly_schedule", "planning_requested"],
        required_inputs=["plant_id"],
        required_evidence=["COMPLIANCE_RULES", "TARIFF_SCHEDULE", "ACTIONS"],
        allowed_tools=["get_tariff_window", "get_roster_coverage", "get_permits", "get_production_context"],
        applicable_plant_capabilities=["proactive_workflows"],
        execution_procedure=["Acquire weekly lock", "Invoke generate_weekly_plan", "Route any actions via governance"],
        output_schema="ProactiveBrief",
        stop_conditions=["plant_not_found"],
        fallback_behavior="Deterministic planning brief with explicit missing-configuration warnings.",
        prompt_version="plan.weekly.v2",
        evaluation_scenarios=["S01", "S14", "S18"],
        allowed_roles=["Plant Manager", "Production Line Supervisor"],
    ),
    ManufacturingSkill(
        skill_id="daily_production_report",
        name="Daily Production Performance & Bottleneck Report",
        version="2.0.0",
        domain="platform",
        description="Compare actual vs target production across lines, quantify downtime records, identify bottlenecks, and compute energy intensity.",
        trigger_conditions=["daily_schedule", "production_report_requested"],
        required_inputs=["plant_id"],
        required_evidence=["PRODUCTION_LINES"],
        allowed_tools=["get_production_context"],
        applicable_plant_capabilities=["production_tracking"],
        execution_procedure=["Query configured plant lines and line transitions", "Compute output variance and energy intensity", "Return typed DailyProductionReportContract"],
        output_schema="DailyProductionReportContract",
        stop_conditions=["plant_not_found"],
        fallback_behavior="Deterministic aggregation from PostgreSQL production and telemetry records.",
        prompt_version="production.daily.v2",
        evaluation_scenarios=["S01", "S14", "S18"],
    ),
    ManufacturingSkill(
        skill_id="investigate_production_loss",
        name="Production-Loss Cross-Domain Investigation",
        version="2.0.0",
        domain="utilities",
        description="Correlate production loss on an active case across telemetry, maintenance history, tariff pressure, and staffing coverage without mutating OT/SCADA.",
        trigger_conditions=["line_output_drop", "production_loss_case"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["PRODUCTION_LINES", "CASE_STATE"],
        allowed_tools=["get_case", "get_production_context", "query_telemetry", "get_maintenance_history", "get_tariff_window", "get_roster_coverage", "list_similar_cases"],
        applicable_plant_capabilities=["production_tracking", "incident_correlation"],
        execution_procedure=["Inspect scoped case and line downtime transitions", "Run bounded cross-domain investigation", "Surface evidence-backed drivers without fabricating savings"],
        output_schema="ProductionLossInvestigation",
        stop_conditions=["case_not_found", "plant_not_found"],
        fallback_behavior="Deterministic line downtime, telemetry, and backlog correlation.",
        prompt_version="production.loss.v2",
        evaluation_scenarios=["S05", "S14", "S15"],
    ),
    ManufacturingSkill(
        skill_id="process_nonconformance",
        name="Nonconformance Report (NCR) to Cross-Domain RCA & CAPA",
        version="2.0.0",
        domain="ehs",
        description="Structure a quality or operational nonconformance into NonconformanceReportContract, correlated 5-Why RCA, and human-approved CAPA draft.",
        trigger_conditions=["quality_deviation", "nonconformance_reported"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["CASE_STATE", "EVIDENCE"],
        allowed_tools=["get_case", "get_production_context", "get_maintenance_history", "get_permits", "search_knowledge"],
        applicable_plant_capabilities=["ehs_case_management"],
        execution_procedure=["Validate case and containment scope", "Build deterministic 5-Why RCA", "Draft approval-gated CAPA action without auto-clearance"],
        output_schema="NonconformanceWorkflowResult",
        stop_conditions=["case_not_found", "plant_not_found"],
        fallback_behavior="Deterministic NCR contract + 5-Why RCA + approval-gated CAPA draft.",
        prompt_version="ncr.capa.v2",
        evaluation_scenarios=["S08", "S14", "S18"],
        allowed_roles=["Plant Manager", "Production Line Supervisor"],
    ),
    ManufacturingSkill(
        skill_id="energy_savings_analysis",
        name="Energy Baseline, Tariff & Savings M&V Investigation",
        version="2.0.0",
        domain="energy",
        description="Run bounded read-only energy anomaly and M&V readiness investigation using tariff windows and meter provenance.",
        trigger_conditions=["energy_spike", "mv_evaluation_requested"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["TARIFF_SCHEDULE", "ENERGY_METERS"],
        allowed_tools=["get_case", "query_telemetry", "get_tariff_window", "get_production_context", "search_knowledge"],
        applicable_plant_capabilities=["energy_savings_mv"],
        execution_procedure=["Inspect meter window & tariff schedule", "Verify baseline provenance", "Output InvestigationReport separating modelled vs verified savings"],
        output_schema="InvestigationReport",
        stop_conditions=["case_not_found", "missing_tariff_schedule"],
        fallback_behavior="Deterministic SEC and M&V gap report.",
        prompt_version="energy.savings.v2",
        evaluation_scenarios=["S02", "S14", "S17"],
    ),
    ManufacturingSkill(
        skill_id="staffing_gap_investigation",
        name="Workforce Coverage Gap & Fatigue-Safe Options Investigation",
        version="2.0.0",
        domain="workforce",
        description="Investigate shift/line coverage deficits with certification and rest-rule provenance while excluding demographic traits.",
        trigger_conditions=["absence_event", "staffing_gap_detected"],
        required_inputs=["plant_id", "case_id"],
        required_evidence=["WORKFORCE_ROSTER", "CERTIFICATIONS"],
        allowed_tools=["get_case", "get_roster_coverage", "get_certifications", "get_production_context", "list_similar_cases"],
        applicable_plant_capabilities=["workforce_eligibility"],
        execution_procedure=["Inspect shift/line requirements", "Verify qualified active roster without protected demographic filters", "Present approval-gated coverage options"],
        output_schema="InvestigationReport",
        stop_conditions=["case_not_found", "missing_roster_snapshot"],
        fallback_behavior="Deterministic certification and overtime-eligibility gap breakdown.",
        prompt_version="workforce.gap.v2",
        evaluation_scenarios=["S04", "S11", "S14"],
        allowed_roles=["Plant Manager", "Workforce Coordinator", "Production Line Supervisor"],
    ),
)

OUT_OF_SCOPE_CLAUDE_PLUGIN_SKILLS: tuple[dict[str, str], ...] = (
    {
        "claude_plugin_skill": "supplier-quote-request",
        "decision": "considered_out_of_scope",
        "rationale": "Commercial procurement RFQ generation and supplier bidding sit outside SmartPlant operational recovery.",
    },
    {
        "claude_plugin_skill": "supplier-escape-to-alternate-source",
        "decision": "considered_out_of_scope",
        "rationale": "Commercial supplier escape and contract switching are ERP procurement workflows, not plant recovery operations.",
    },
    {
        "claude_plugin_skill": "cad-trade-study / procurement-optimization",
        "decision": "considered_out_of_scope",
        "rationale": "CAD geometry inspection and general purchasing optimization are excluded from SmartPlant v2 operational scope.",
    },
    {
        "claude_plugin_skill": "mcp-external-connectors",
        "decision": "considered_out_of_scope",
        "rationale": "SmartPlant uses internal typed Python service tools and read-only OT/IT adapters instead of MCP client/server transports.",
    },
)


class SkillRegistry:
    """In-process registry for versioned manufacturing skills mapped onto SmartPlant backend services."""

    def __init__(self, skills: tuple[ManufacturingSkill, ...] = _SKILLS) -> None:
        self._skills: dict[str, ManufacturingSkill] = {skill.skill_id: skill for skill in skills}

    def list_skills(self) -> list[ManufacturingSkill]:
        return [self._skills[k] for k in sorted(self._skills)]

    def get(self, skill_id: str) -> ManufacturingSkill:
        skill = self._skills.get(skill_id)
        if skill is None:
            raise KeyError(f"Unknown manufacturing skill '{skill_id}'.")
        return skill

    def select_skills_for_case(self, case: IncidentCase, *, trigger: str = "case_graph") -> list[ManufacturingSkill]:
        """Deterministically choose matching investigation/coordination skills for a scoped incident case."""
        domains = {str(d).lower() for d in (case.domains_involved or [])}
        if case.primary_domain:
            domains.add(case.primary_domain.lower())
        selected_ids: list[str] = ["data_readiness_assessment"]
        if "utilities" in domains:
            selected_ids.append("equipment_breakdown_diagnosis")
        if "energy" in domains:
            selected_ids.append("energy_anomaly_investigation")
        if "workforce" in domains:
            selected_ids.append("workforce_coverage_investigation")
        if "ehs" in domains:
            selected_ids.append("ehs_incident_investigation")
        if len(domains) >= 2 or trigger == "S14":
            selected_ids.append("cross_domain_root_cause")
        selected_ids.append("recovery_plan_generation")
        if case.status in {"Pending Verification", "Verifying", "Verification Failed"}:
            selected_ids.append("recovery_verification")
        return [self._skills[sid] for sid in selected_ids if sid in self._skills]

    def check_skill_prerequisites(
        self,
        db: Session,
        *,
        skill_id: str,
        plant_id: str,
        actor: ActorContext | None = None,
        case_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> SkillPrerequisiteReport:
        skill = self.get(skill_id)
        now = ensure_utc(now_utc or utcnow())
        missing_inputs: list[str] = []
        missing_evidence: list[str] = []
        notes: list[str] = []
        perm_ok = True

        if actor is not None:
            if actor.role not in VALID_ROLES or actor.role not in skill.allowed_roles:
                perm_ok = False
                notes.append(f"Role '{actor.role}' is not authorized to invoke skill '{skill_id}'.")
            if actor.allowed_plant_ids and plant_id not in actor.allowed_plant_ids:
                perm_ok = False
                notes.append(f"Actor lacks entitlement to plant '{plant_id}'.")

        plant = db.get(Plant, plant_id)
        if plant is None:
            return SkillPrerequisiteReport(
                skill_id=skill.skill_id, version=skill.version, plant_id=plant_id,
                ready=False, missing_inputs=["valid_plant"], permission_ok=perm_ok, notes=notes,
            )

        if "case_id" in skill.required_inputs:
            if not case_id:
                missing_inputs.append("case_id")
            else:
                case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
                if case is None:
                    missing_inputs.append("scoped_case_id")

        if "ENERGY" in "".join(skill.required_evidence) or skill.domain == "energy":
            if not db.scalar(select(TariffSchedule.id).where(TariffSchedule.plant_id == plant_id).limit(1)):
                missing_evidence.append("tariff_schedule")

        readiness = assess_plant_data_readiness(db, plant=plant, now_utc=now)
        if readiness.get("overall_status") == "blocked":
            missing_inputs.extend(str(k) for k in readiness.get("missing_configuration_keys", []))
            notes.append("Live plant readiness has missing required configuration keys.")

        if not plant.is_synthetic and "SENSOR" in skill.required_evidence:
            has_live_tel = db.scalar(
                select(TelemetryReading.id)
                .where(TelemetryReading.plant_id == plant_id, TelemetryReading.is_synthetic.is_(False))
                .limit(1)
            )
            if not has_live_tel:
                missing_evidence.append("live_telemetry_readings")

        ready = perm_ok and not missing_inputs and not missing_evidence
        return SkillPrerequisiteReport(
            skill_id=skill.skill_id,
            version=skill.version,
            plant_id=plant_id,
            ready=ready,
            missing_inputs=sorted(set(missing_inputs)),
            missing_evidence=sorted(set(missing_evidence)),
            permission_ok=perm_ok,
            notes=notes,
        )

    def execute_skill(
        self,
        db: Session,
        *,
        skill_id: str,
        plant_id: str,
        actor: ActorContext,
        now_utc: datetime | None = None,
        case_id: str | None = None,
    ) -> SkillExecutionResult:
        """Execute a versioned manufacturing skill safely through existing backend services (never bypassing governance)."""
        from app.agentic.investigator import investigate_case_bounded
        from app.services.proactive_workflows import generate_daily_brief, generate_weekly_plan
        from app.services.recovery_coordinator import log_audit, run_recovery_verification

        now = ensure_utc(now_utc or utcnow())
        skill = self.get(skill_id)
        prereq = self.check_skill_prerequisites(db, skill_id=skill_id, plant_id=plant_id, actor=actor, case_id=case_id, now_utc=now)
        if not prereq.permission_ok:
            raise PermissionError(f"Forbidden to execute skill '{skill_id}' as role '{actor.role}'.")
        if not prereq.ready:
            return SkillExecutionResult(
                skill_id=skill.skill_id, version=skill.version, prompt_version=skill.prompt_version,
                plant_id=plant_id, case_id=case_id, status="prerequisite_missing", prerequisites=prereq, output={},
            )

        plant = get_plant(db, plant_id)
        output: dict[str, Any]
        if skill_id in {"plant_onboarding", "data_readiness_assessment"}:
            output = assess_plant_data_readiness(db, plant=plant, now_utc=now)
        elif skill_id == "daily_plant_pulse":
            brief = generate_daily_brief(db, plant=plant, now_utc=now)
            output = {"brief_id": brief.id, "period_key": brief.period_key, "summary": brief.summary_text, "payload": brief.payload}
        elif skill_id == "weekly_operational_plan":
            plan = generate_weekly_plan(db, plant=plant, now_utc=now)
            output = {"brief_id": plan.id, "period_key": plan.period_key, "summary": plan.summary_text, "payload": plan.payload}
        elif skill_id in {
            "energy_anomaly_investigation",
            "equipment_breakdown_diagnosis",
            "workforce_coverage_investigation",
            "ehs_incident_investigation",
        }:
            assert case_id is not None
            rep = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=now, allow_llm=False)
            output = rep.model_dump(mode="json")
        elif skill_id == "energy_savings_analysis":
            from app.services.agents.energy_agent import compute_energy_overview

            assert case_id is not None
            rep = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=now, allow_llm=False)
            output = rep.model_dump(mode="json")
            output["domain_context"] = compute_energy_overview(db, now, plant_id=plant_id)
        elif skill_id == "staffing_gap_investigation":
            from app.services.agents.workforce_agent import (
                asset_skill_requirement,
                current_shift_for_time,
                evaluate_workforce_candidates,
            )

            assert case_id is not None
            scoped_wf_case = db.scalar(
                select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id)
            )
            rep = investigate_case_bounded(db, plant_id=plant_id, case_id=case_id, now_utc=now, allow_llm=False)
            output = rep.model_dump(mode="json")
            asset_hint = (
                scoped_wf_case.affected_assets[0]
                if scoped_wf_case is not None and scoped_wf_case.affected_assets
                else None
            )
            line_hint = (
                scoped_wf_case.affected_lines[0]
                if scoped_wf_case is not None and scoped_wf_case.affected_lines
                else None
            )
            req_skill = "Electrical"
            need_loto = False
            if asset_hint:
                req_skill, need_loto = asset_skill_requirement(db, plant_id, asset_hint)
            eligible, excluded = evaluate_workforce_candidates(
                db,
                required_skill=req_skill,
                target_shift=current_shift_for_time(db, now, plant_id),
                target_line_id=line_hint,
                need_loto=need_loto,
                case_id=case_id,
                persist=False,
                plant_id=plant_id,
            )
            output["domain_context"] = {
                "required_skill": req_skill,
                "eligible_count": len(eligible),
                "excluded_count": len(excluded),
                "candidates": [
                    {
                        "employee_id": c.employee_id,
                        "role": c.role,
                        "shift_id": c.shift_id,
                        "eligible": c.eligible,
                        "reasons": c.reasons,
                        "excluded_reasons": c.excluded_reasons,
                        "score": c.score,
                    }
                    for c in [*eligible[:5], *excluded[:5]]
                ],
            }
        elif skill_id == "daily_production_report":
            from app.services.production_reporting import generate_daily_production_report

            output = generate_daily_production_report(db, plant_id=plant_id, now_utc=now).model_dump(mode="json")
        elif skill_id == "investigate_production_loss":
            from app.services.production_reporting import investigate_production_loss

            assert case_id is not None
            output = investigate_production_loss(db, plant_id=plant_id, case_id=case_id, actor=actor, now_utc=now)
        elif skill_id == "process_nonconformance":
            from app.services.ncr_workflow import process_nonconformance

            assert case_id is not None
            scoped_case = db.scalar(select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id))
            assert scoped_case is not None
            ncr, rca, capa = process_nonconformance(
                db,
                plant_id=plant_id,
                actor=actor,
                defect_or_deviation=scoped_case.title,
                line_id=scoped_case.affected_lines[0] if scoped_case.affected_lines else None,
                asset_id=scoped_case.affected_assets[0] if scoped_case.affected_assets else None,
                case_id=case_id,
                severity="High",
                create_capa=True,
                now_utc=now,
            )
            output = {
                "ncr": ncr.model_dump(mode="json"),
                "rca": rca.model_dump(mode="json"),
                "capa": capa.model_dump(mode="json") if capa is not None else None,
            }
        elif skill_id == "cross_domain_root_cause":
            from app.services.rca_capa import build_cross_domain_rca

            assert case_id is not None
            output = build_cross_domain_rca(db, plant_id=plant_id, case_id=case_id, now_utc=now).model_dump(mode="json")
        elif skill_id == "root_cause_capa":
            from app.services.rca_capa import generate_capa_draft

            assert case_id is not None
            output = generate_capa_draft(db, plant_id=plant_id, case_id=case_id, actor=actor, now_utc=now).model_dump(mode="json")
        elif skill_id == "recovery_verification":
            assert case_id is not None
            ver = run_recovery_verification(db, case_id=case_id, now_utc=now, actor=actor, plant_id=plant_id)
            output = dict(ver)
        elif skill_id == "recovery_plan_generation":
            from app.services.recovery_option_ranker import build_recovery_option_plan

            assert case_id is not None
            scoped_plan_case = db.scalar(
                select(IncidentCase).where(IncidentCase.id == case_id, IncidentCase.plant_id == plant_id)
            )
            assert scoped_plan_case is not None
            output = build_recovery_option_plan(db, case=scoped_plan_case, now_utc=now)
        elif skill_id == "shift_handover":
            from app.services.recovery_coordinator import generate_shift_handover

            ho = generate_shift_handover(db, actor=actor, now_utc=now, plant_id=plant_id)
            output = {
                "handover_id": ho.id,
                "handover_code": ho.handover_code,
                "plant_id": ho.plant_id,
                "from_shift": ho.from_shift,
                "to_shift": ho.to_shift,
                "readiness_score": ho.readiness_score,
                "readiness_notes": ho.readiness_notes,
                "draft_summary": ho.draft_summary,
                "summary_source": ho.summary_source,
                "unresolved_cases": ho.unresolved_cases,
                "pending_mv_records": ho.pending_mv_records,
                "open_ehs_items": ho.open_ehs_items,
            }
        elif skill_id == "operational_whatif":
            from app.services.whatif_service import run_case_whatif_comparison

            assert case_id is not None
            output = run_case_whatif_comparison(db, plant_id=plant_id, case_id=case_id, now_utc=now).model_dump(mode="json")
        else:
            raise KeyError(f"Skill '{skill_id}' is not wired to an executable backend service.")

        audit: AuditEvent = log_audit(
            db,
            plant_id=plant_id,
            case_id=case_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            actor_issuer=actor.issuer,
            actor_subject=actor.subject,
            kind="skill_executed",
            message=f"Executed manufacturing skill '{skill.skill_id}' v{skill.version}.",
            details={
                "skill_id": skill.skill_id,
                "skill_version": skill.version,
                "prompt_version": skill.prompt_version,
                "domain": skill.domain,
            },
            at_utc=now,
        )
        return SkillExecutionResult(
            skill_id=skill.skill_id,
            version=skill.version,
            prompt_version=skill.prompt_version,
            plant_id=plant_id,
            case_id=case_id,
            status="succeeded",
            prerequisites=prereq,
            output=output,
            audit_event_id=audit.id,
        )

    def classify_skill(
        self,
        db: Session,
        *,
        skill_id: str,
        plant_id: str,
        actor: ActorContext | None = None,
        case_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> SkillClassificationReport:
        """Classify a manufacturing skill's real executability for a given plant/case environment."""
        skill = self.get(skill_id)
        prereq = self.check_skill_prerequisites(
            db, skill_id=skill_id, plant_id=plant_id, actor=actor, case_id=case_id, now_utc=now_utc
        )
        wired = _WIRED_SERVICE_MAP.get(skill_id)
        notes = list(prereq.notes)
        classification: SkillClassificationStatus
        if wired is None:
            classification = "metadata_registration_only"
        elif skill_id == "operational_whatif":
            try:
                from ortools.sat.python import cp_model  # noqa: F401
                classification = (
                    "executable"
                    if prereq.ready
                    else "blocked_by_missing_data"
                    if prereq.permission_ok
                    else "partially_executable"
                )
            except Exception:
                classification = "unsupported_in_current_environment"
                notes.append("OR-Tools CP-SAT solver extension unavailable in current Python runtime.")
        elif not prereq.permission_ok:
            classification = "partially_executable"
        elif prereq.ready:
            classification = "executable"
        else:
            classification = "blocked_by_missing_data"

        return SkillClassificationReport(
            skill_id=skill.skill_id,
            version=skill.version,
            domain=skill.domain,
            classification=classification,
            wired_service=wired or "unwired",
            output_schema=skill.output_schema,
            missing_inputs=prereq.missing_inputs,
            missing_evidence=prereq.missing_evidence,
            permission_ok=prereq.permission_ok,
            notes=notes,
        )

    def classify_all_skills(
        self,
        db: Session,
        *,
        plant_id: str,
        actor: ActorContext | None = None,
        case_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> list[SkillClassificationReport]:
        return [
            self.classify_skill(
                db, skill_id=skill.skill_id, plant_id=plant_id, actor=actor, case_id=case_id, now_utc=now_utc
            )
            for skill in self.list_skills()
        ]


skill_registry = SkillRegistry()
