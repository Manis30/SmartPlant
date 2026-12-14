# Deterministic Recovery Option Ranking

The recovery coordinator compares the structured options already produced by Utilities/Equipment, Energy, Workforce, and EHS agents. It does not ask an LLM to invent options, select tools, alter policy, create approvals, or execute work. Workforce vendor standby options are read only from the Workforce agent's structured roster assessment; a ranked vendor option is advisory and does not dispatch a vendor.

## Flow

1. A domain event updates a correlated case and stores its usual finding, evidence, recommendation, action, and approval records.
2. The coordinator loads each recommendation's case-scoped evidence and current action/policy state.
3. It blocks options with missing or cross-case evidence, stale or blocking-quality evidence, plant-scope mismatch, unresolved EHS hazards, missing restricted-action approval policy, invalid action-bound approval state, ineligible live workforce candidates, or failed/missing dependencies.
4. It scores only feasible options. Numeric impacts are normalized within that case and within the same measurement type; cost assumes the plant's one configured currency. Missing score inputs contribute zero rather than improving an option's rank and are shown as unavailable.
5. It records a ranked list, separately lists blocked and completed options, marks linked dependent actions as prerequisites, and groups domain-supplied staffing alternatives or duplicate same-resource actions as alternatives when neither depends on the other. The top feasible option is a human-review recommendation, never an execution command.

## Configurable thresholds and weights

Values use the existing plant `RuleThreshold` configuration. Weight keys are `recovery_rank_weight_production_impact`, `recovery_rank_weight_recovery_time`, `recovery_rank_weight_energy_impact`, `recovery_rank_weight_workforce_feasibility`, `recovery_rank_weight_cost`, `recovery_rank_weight_confidence`, and `recovery_rank_weight_urgency`. Defaults are respectively `0.30`, `0.15`, `0.10`, `0.15`, `0.10`, `0.10`, and `0.10`; configured weights are clamped to 0–1 and normalized to sum to 1. If all configured weights are zero, validated defaults are used.

`recovery_rank_max_evidence_age_seconds` defaults to 3600 and is bounded to 60–86400 seconds. `recovery_rank_max_recovery_minutes` defaults to 480 and is bounded to 1–1440 minutes. These are safe defaults, not a substitute for the plant's response-time and evidence-retention policy. Score components expose the normalized raw value, weight, weighted contribution, and a reason.

## Persistence and reassessment

The latest plan is stored in `incident_cases.business_impact.recovery_option_plan`. Up to ten prior distinct plan snapshots are retained in `recovery_option_plan_history`; each ranking also writes an audit event with its plan ID and option outcomes. The existing JSONB column supports this, so no schema migration is needed. Current integrations rerank after correlated Utilities, Energy, Workforce, and EHS events, and after action/approval changes or recovery verification for cases that already have a ranked plan. Evidence freshness is evaluated whenever ranking runs; expiry alone does not schedule a run. Time-based freshness refresh and immediate reranking after policy configuration changes need a future trigger.

## Deployment configuration

Operators should set per-plant weight and threshold rows through the existing configuration administration path after agreeing on units and operational priorities. Live plants must provide current telemetry, workforce roster imports, employee skill/certification records, vendor headroom, line/asset mappings, and current restricted-action policies. Until those source records are available and fresh, affected options are blocked or marked with reduced confidence. Vendor options require current `vendor_dispatch` approval policy and current contract headroom; SmartPlant does not create a dispatch action or connect to external vendor portals in this workflow.
