# Backend API changes

This log tracks changes to the SmartPlant backend API after commit `5d7ceb9`. WP-00 establishes the log. Clients can continue using the API at that baseline.

Add an entry in the same pull request that changes a request or response. Put the newest entry first and identify the work package, HTTP method, and route in the heading. Use the following fields for each entry.

| Field | What to record |
| --- | --- |
| Previous contract | The affected request or response fields, types, required values, or status codes before the change. |
| New contract | The replacement shape or behavior. Include an example when the difference is easier to see in JSON. |
| Compatibility | State whether the change is breaking and which existing callers it affects. |
| Client migration | Give the steps callers need to take and any transition deadline. If callers need no changes, say so. |

## Exact source-event lookup and per-result knowledge provenance

| Endpoint | Previous contract | New contract | Compatibility and client migration |
| --- | --- | --- | --- |
| `GET /api/v1/events/sources` | Filter by domain and status, then inspect the paginated results. | Optional `idempotency_key` filters for an exact key within the authorized plant before pagination. | Additive. Existing callers can omit the filter. For replay verification, supply the event's domain, status, and idempotency key. |
| `GET /api/v1/knowledge/search` | Results shared a search-level vector backend and retrieval mode even when individual rows used lexical ranking. | Each result reports the backend and mode that contributed to its score. Lexical-only results return `db_vector_backend: "none"` and a `degraded_lexical_only_*` mode. | The response shape is unchanged. Consumers that enumerate backend values should handle `"none"` as lexical-only retrieval. |

## WP-12–WP-18 · Additive SmartPlant AI v2 Endpoints

- **Knowledge & Retrieval**: `POST /api/v1/knowledge/documents` and `GET /api/v1/knowledge/search` ingest versioned text/Markdown/PDF-text documents into `knowledge_chunks` and return plant-scoped passages explicitly flagged `untrusted_data: true`. Requires Plant Manager role for writes.
- **Compliance Packs**: `POST /api/v1/compliance/packs/{pack}/install` (`india` | `eu`), `GET /api/v1/compliance/rules`, and `POST /api/v1/compliance/rules/{rule_code}/review`. Pack rules remain `status: "draft"` with `parameters: null` until Plant Manager review supplies explicit parameters and a non-empty `source_ref`; responses always include the non-certification notice.
- **Live Energy Baselines & Scope 2**: `POST /api/v1/energy/baseline-models/fit` stores OLS regression models with $R^2$ and CV-RMSE validity gates; `POST /api/v1/energy/scope2` returns `supported: false` unless a reviewed `emissions_factor` compliance rule exists.
- **Utilities Condition**: `POST /api/v1/utilities/assets/{asset_id}/condition` computes an asset-class statistical health index and explicitly non-calibrated heuristic time-to-threshold (`calibrated_rul: false`).
- **Autonomy Console & Kill Switch**: `GET /api/v1/autonomy/console`, `POST /api/v1/autonomy/policies/{action_kind}/mode` (`shadow` | `supervised` | `auto`), and `POST /api/v1/autonomy/kill-switch` (`plant` | `domain` | `action_kind`). Preserves `PlantActionPolicy.tier` semantics; `auto` promotion requires quantitative criteria plus explicit Plant Manager authorization.
- **Impact Ledger Export & Briefs & Pilot**: `GET /api/v1/impact-ledger/export?format=json|csv` (deduplicated via `double_count_key`), `GET /api/v1/briefs/daily`, `GET /api/v1/briefs/weekly`, `GET /api/v1/compliance/calendar`, `GET /api/v1/cases/{case_id}/graph-steps`, `GET /api/v1/audit/export`, and `GET /api/v1/pilot/report-30d`. All additions are strictly additive and backwards compatible.

## WP-10 · Case detail, verification and MES ingestion

Case detail adds a nullable `recovery_window` with its status, observation window and evidence checks. A live case may return `Verifying` before `Closed`; treat it as an open case. A repeated check inside the configured interval can return `deferred: verification_rate_limited`. An accepted MES update may include `missing_key` for a verification attempt that needs plant configuration.

## WP-09 · GET /api/v1/operations/value-summary and Energy responses

Empty action and verification percentages now return null instead of 100. Missing savings, pending estimates, and live current power can also be null. Consumers should display an unavailable state and only format values when present. A zero still represents an available value of zero.

A live manual Energy trigger reports `energy_value_stage: unavailable` until it has a defensible estimate. Pending M&V records preserve null estimates, and the ledger records the reason. Synthetic triggers label their estimates with the scenario basis. Equipment and staffing alternatives without a defensible comparison return null time or cost fields.

## WP-08 · POST /api/v1/ehs/incidents/{ehs_id}/clear

The clearance endpoint checks the completed action for that individual report. A live caller who reported, approved, started or completed the action receives HTTP 403. An incomplete identity trail or existing clearance returns HTTP 409. These are stricter preconditions with the same success shape. Use a separate authorized OIDC session and reassess legacy actions with incomplete identity evidence.

## WP-07 · GET /api/v1/cases and GET /api/v1/cases/{case_id}

Responses add nullable `last_event_at_utc` and `repeat_of_case_id`. Previously case responses only exposed opening and closing times. The last event is the newest accepted, good-quality source observation linked to the case. The repeat link identifies a closed predecessor with evidence for the same triggering asset. This is additive. Consumers can display the new fields when present.

## WP-06 · POST /api/v1/integrations/imports/workforce-roster-csv

Live CSV uploads previously accepted blank rest or overtime fields. Provide `active`, `weekly_off`, `ot_week_hours`, `ot_week_as_of_utc` and `rest_hours_as_of_utc` for each row, plus either `hours_since_last_shift` or `last_shift_end_utc`. Both observation timestamps must be timezone aware and within 24 hours of receipt. Plant policy can require a shorter window for eligibility. Blank or invalid evidence rejects the upload. Reimport existing rosters to provide observed times.

`loto_valid_until` accepts a date. The optional `certifications` column accepts a JSON object of skill codes mapped to expiry dates and replaces that employee's certificate snapshot. `LOTO` and `Lockout/Tagout` map to the same credential. Readiness adds `employees_with_current_observations` to the Workforce domain result.

The live plant master import now accepts `skills` with `code` and `requires_certification`, and `asset_skills` with `asset_id`, `skill_code`, and `requires_loto`. Both collections are optional in the request. Live maintenance eligibility requires a configured mapping. The response adds counts for the new collections.

## WP-05 · GET /api/v1/data-readiness and live configuration endpoints

Live readiness adds `missing_configuration_keys`, a list of missing or invalid numeric settings, and can return a blocked state while configuration is incomplete. A live evaluation that depends on a missing setting can return HTTP 409 with `status: configuration_required` and `missing_key`. Previously some evaluations used defaults. Use readiness and the named key to complete site configuration before retrying.

`PUT /api/v1/config/thresholds` can create a supported numeric setting for a live plant. Previously an absent row returned HTTP 404. Invalid supported numeric values receive 422. The existing success shape is unchanged.

Plant master imports now require each line's `unit_name`. Previously it defaulted to `units`. Sensors can optionally specify a `rule_code`; configured rules require the applicable alarm limits. Update line imports to send the customer unit explicitly.

## WP-04 · POST /api/v1/events/utility and related intake routes

Utility intake now accepts 1–300 finite readings and an age offset from 0 to 86400 seconds. Live requests require `source_ts_utc` and `idempotency_key`. Previously these fields were optional and burst size was unrestricted. Timestamp validation can return HTTP 422 for utility, Energy triggers and EHS panel intake. A new request can be at most 30 seconds ahead of server receipt. The backfill window is 24 hours for utility and Energy and five minutes for panel alarms.

The utility endpoint returns the existing job with HTTP 202 when the key is already queued and returns HTTP 200 with `status: suppressed_duplicate` and `original_result` when processing has completed. This applies across sync and async requests. Changed payloads can return HTTP 409. Clients should keep the original key and payload on retries, poll the returned job ID when queued, and generate a new key for each distinct event.

## WP-01 · GET /api/v1/ready

Previously the probe returned a numeric `seeded_plants` count and HTTP 503 when the count was zero. Under the API login an unauthenticated probe has no plant scope. The probe now checks connectivity and schema access, and returns `null` for `seeded_plants`. This is a breaking change for clients that require a number. Use the HTTP status for readiness and the authenticated plants endpoint for the caller's visible plants.
### WP-11 production context observations

`ProductionContextEventRequest` accepts optional `good_units_total`, `scrap_units_total`, `planned_stop`, and `stop_reason_code` fields. Existing requests remain compatible. Accepted observations are persisted as immutable line transitions and are used for measured downtime only when a same-line unplanned stop has a later running observation.

Impact responses may now include `production_output_observed` as a measured good-unit counter delta. This is additive and is not a production-loss or savings claim.

Energy M&V remains response-compatible. A matched window below `min_detectable_savings_kwh` is returned as `Measured_NoSavings`, not `Verified`.

Service-account creation now requires `expires_at_utc`. Account listings add expiry and last-use timestamps. Existing accounts receive a one-time migration expiry and must be rotated.

`GET /api/v1/events/workers` adds a `queue` object with total, pending, dead-letter, and expired-lease counts plus an observation timestamp. Existing worker fields are unchanged.

Recovery-plan score components remain additive. Ranker v2 uses plant-configured reference values for production impact, energy impact, and cost; live plants without these settings fail closed.

Added `POST /api/v1/handovers/{handover_code}/acknowledge`. It is idempotent and records the authenticated issuer and subject.

Plant and adapter status responses add `operating_mode`. This is additive; `is_synthetic` remains available for compatibility.

Added `POST /api/v1/manual-issues` for authenticated advisory issue reports. Reports are plant-scoped, identity-stamped, auditable, and never treated as executed work.

Added `GET /api/v1/manual-issues`, returning at most 200 latest plant-scoped reports with provenance.
MES observations used for impact attribution are now selected by plant, affected line, synthetic/live provenance, quality, and configured time window. Source events are not relinked to cases, so verification holds are not superseded by every MES sample.
Plant and adapter status responses add `production_source_mode` as an additive field. Valid modes are `mes`, `counter`, and `manual`; the value is descriptive until the corresponding source is configured.
Added `POST /api/v1/production/manual-observation`. The authenticated recorder must provide a distinct confirmer issuer and subject; the observation is stored as confirmed evidence and never directly closes a case.
Added `GET /api/v1/energy/detect`. It returns deterministic opportunities and blocked reasons from configured line SEC evidence; it does not create cases, actions, or approvals.
Added `GET /api/v1/metrics`, disabled by default and protected by `X-Metrics-Token` when enabled. It exposes only operational gauges and no plant payloads or personal data.
`GET /api/v1/ready` now performs an additional production-only runtime-role check. Development and test readiness behavior is unchanged.
Workforce analytics returns an additive `disabled` response when live-plant employee analytics is turned off by privacy policy.
Added `POST /api/v1/integrations/service-accounts/{id}/rotate`. It returns a replacement token once, links `rotated_from_id`, shortens the old credential to a 15-minute overlap, and requires OIDC plus configuration permission.
`GET /api/v1/audit/integrity` now requires the Plant Manager role and accepts bounded `offset`/`limit` pagination (default 500, maximum 2,000). The response adds pagination metadata; existing integrity fields remain compatible.
Correlated energy and workforce findings now derive confidence from measured evidence quality and include a `confidence_basis` metric; unavailable live evidence is no longer represented by a fabricated confidence score.
Workforce staffing-gap and reassessment findings now use the same evidence-based confidence contract and expose their confidence basis.
Human-reported EHS findings now derive confidence from the recorded incident evidence and expose its basis.
EHS clearance recommendations and their approval-gated actions now use the same evidence-derived confidence value.
Workforce replacement actions and recovery-priority confidence now reflect current eligible-worker evidence rather than fixed constants.
EHS case-level confidence and priority scoring now use the recorded incident evidence instead of fixed confidence constants.
Workforce absence case, priority, and replacement-action confidence now derive from the persisted absence source event.
Correlated maintenance staffing actions now derive confidence from current roster freshness and candidate eligibility.
Allow-listed digital recheck actions now derive confidence from the recommendation's evidence references and plant mode.
Workforce change cases now derive case confidence from their persisted source event.
Workforce absence recommendations now report unavailable confidence when the live roster is stale or unavailable.
Correlated workforce approval recommendations now use the current roster evidence confidence.
Equipment-recovery staffing recommendations now use current candidate eligibility and roster freshness confidence.
Workforce absence deployment recommendations now fail closed when no fresh eligible candidate exists.
Workforce change alternatives now expose evidence-derived confidence; unfilled gaps remain unavailable rather than receiving a fabricated score.

Recovery recommendations accept JSON `null` for unavailable confidence. Clients should render it as unavailable. Legacy numeric case, action, and finding fields use a zero contribution where mapped from unavailable evidence. An EHS incident report records a `reported_unverified` finding basis.

The existing copilot response contract is unchanged. Free-text operator questions now receive the deterministic response to keep raw operator text local.

The read-only permit feed accepts an optional timezone-aware `expires_at_utc`. Omitting it preserves the last supplied expiry. Explicit null records an unknown deadline. Permit reads expose `expires_at_utc` and nullable `expiry_elapsed`. The worker emits `sentinel_signal` outbox events for permit and certification deadlines, with their corresponding plant-scoped entries in `/api/v1/events/sources`.

The same `sentinel_signal` event carries configured telemetry episode transitions and newly observed source-quality degradation. The event uses a source-event ID for traceability. Equipment, kW, and power factor signals can open or update an advisory case. A case verification response can return `deferred: "sentinel_recovery_unverified"` with source-event IDs and blocking reasons. The route creates no work actions or approvals.

Agent traces add nullable `investigation_report`. When present, it contains case-scoped citations with observed quality and freshness, evidence-supported hypotheses, suggested checks, and missing evidence. Related records and untrusted procedure references are contextual. Earlier runs and non-Investigator traces return null.

`POST /api/v1/optimization/load-shift` evaluates a plant-scoped 15-minute load scenario for an open case. It accepts baseline watts excluding the modeled loads, mandatory load durations and allowed operating windows, fixed starts for critical loads, and the prior billed peak. Optional production-order references constrain the end of each load's run using the order due time. Tariffs and demand constraints come from plant configuration. The response includes the checked schedule, binding constraints or infeasibility reasons, the exact cost fraction in plant currency, input hash, and audit ID. Scenario results are estimated or unavailable. They do not create actions or update plant schedules.

`POST /api/v1/optimization/shift-cover` evaluates skill-specific staffing needs for an open case and the active shift. It returns proposed employee IDs, approval requirements, cost estimates in hundredths of the plant currency, and uncovered headcount. The roster CSV accepts paired optional `recovery_assignable_minutes` and `recovery_capacity_as_of_utc` fields. Live optimization excludes candidates missing a current capacity observation. VMS roster import timestamps each imported vendor's own capacity. The staffing endpoint is available to the Workforce Coordinator and Plant Manager with employee analytics enabled on live plants.

`POST /api/v1/optimization/maintenance-window` evaluates existing `ut_restore` actions for the remainder of the active shift. Submit each action's duration, parts-ready time and source reference, proposed production and crew availability windows, live permit ID, and scenario costs in hundredths of plant currency. The backend checks the assigned crew, task prerequisites, current permit scope and expiry, downstream dependencies, and production-order deadlines. The response includes a checked advisory schedule or blocking reasons and an audit reference. Work actions and CMMS drafts are unchanged.

Permit intake and reads add optional `asset_id`, `loto_state`, and `loto_observed_at_utc`. A new source update without LOTO data clears the prior LOTO observation. Recovery options can include `safety_critic` verdicts with evidence codes and blocking reasons. Live action approval and start may now reject work if scope, evidence, personnel, permits, or LOTO cannot be confirmed. Live physical follow-up requires an active permit tied to the case and asset that covers the action deadline when one is recorded.

Plant Managers can publish a reviewed site matrix with `POST /api/v1/ehs/risk-matrices`. Authorized EHS operations roles can fetch the current version at `GET /api/v1/ehs/risk-matrices/current` and record or list incident reviews at `/api/v1/ehs/incidents/{ehs_id}/reviews`. Reviews cover risk assessments, inspections, and investigations. Case-bound evidence and a permanent review key are required. The list includes related corrective actions and the advisory near-miss label.

Live clearance additionally requires a current passed reinspection that cites the same completed CAPA work evidence supplied to the clearance endpoint. Configure the plant's `ehs_reinspection_max_age_seconds` before live clearance. Synthetic clearance keeps its existing approval and evidence flow.
