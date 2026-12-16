# SmartPlant AI Shadow-Mode Pilot Onboarding Checklist

## 1. Read-Only Pre-Pilot Verification
- [ ] Confirm `APP_ENV=production`, `AUTH_MODE=oidc`, `ALLOW_DEMO_AUTH=false`, and customer OIDC issuer/audience/JWKS configured.
- [ ] Provision `smartplant_migrator`, `smartplant_api`, and `smartplant_worker` PostgreSQL roles (`scripts/postgres/provision_runtime_roles.sql`) and verify forced RLS (`GET /api/v1/ready`).
- [ ] Confirm site compliance pack (`india` or `eu`) installed as `draft` and each required rule reviewed by an authorized Plant Manager with explicit `source_ref`.
- [ ] Configure plant tariffs (`TariffSchedule`), meter boundaries (`MeterBoundary`), fit initial `EnergyBaselineModel` ($R^2 \ge 0.55$), and confirm all `PlantActionPolicy` entries begin in `autonomy_mode="shadow"` or `"supervised"`.

## 2. Customer Data Mapping Template
| SmartPlant Concept | Customer Source System | Required Fields |
| --- | --- | --- |
| Telemetry & Meters | Historian / OPC UA / MQTT via `edge/collector` | `sensor_id`, `value`, `unit`, `quality_flag`, `ts_utc`, `idempotency_key` |
| Production Orders & States | MES / Counter | `line_id`, `status`, `good_units_total`, `due_utc` |
| Workforce & Certs | HRMS CSV / Integration (pseudonymous IDs) | `employee_id`, `skills`, `certifications`, `ot_week_as_of_utc`, `rest_hours_as_of_utc` |
| Permits & LOTO | PTW / EHS System | `permit_id`, `zone_id`, `asset_id`, `loto_state`, `expires_at_utc` |

## 3. 30-Day Shadow Evaluation Criteria & Acceptance Gates
- Use `GET /api/v1/pilot/report-30d` to separate `observed_outcomes`, `shadow_recommendations`, `estimated_opportunities`, and `verified_results` before requesting Plant Manager sign-off to move eligible T1/T2 policies out of shadow mode.
- **Pilot Acceptance Criteria**: zero cross-tenant isolation leaks under `smartplant_api`/`smartplant_worker` forced RLS, zero unapproved physical/restricted action executions, explicit `modelled` vs `verified` financial/energy accounting, deterministic fallbacks active on Domo outage, and 30-day shadow alignment tracked in `action_track_record`.

## 4. Six Executable Manufacturing Use Cases (Synthetic Baseline)
| Scenario | Scope | Authoritative Workflow & Verification |
| --- | --- | --- |
| **A. Compressor Deterioration** | Utilities + Knowledge + Workforce | Vibration/pressure excursion -> SOP retrieval (`MAN-AC01`) -> asset dependency & maintenance history -> approval-gated isolation -> post-action stability check or explicit `Pending`/`Inconclusive`. |
| **B. Energy Demand & Waste** | Energy + OR-Tools Load Shift | OLS regression baseline -> peak/standby detection -> CP-SAT load shift + independent checker -> M&V pending until comparable metered post-action window passes. |
| **C. Workforce Shortage** | HRMS/VMS + CP-SAT Cover | Unplanned absence -> certification/rest (>=11h)/OT-cap filtering -> CP-SAT staffing & vendor standby -> approval-gated options -> verified return-from-absence coverage recovery. |
| **D. Maintenance Permit Expiry** | EHS PTW/LOTO + Maintenance Opt | Detects expiring permit / missing LOTO -> Safety Critic blocks (`permit_missing_stale_or_expired`) -> reschedules within valid permit slots via CP-SAT; never auto-renews permits. |
| **E. Production Loss, NCR & CAPA** | MES + Reporting + RCA/CAPA | Plant-local day boundary reporting, merged overlapping downtime, strict OEE gating, cumulative-order trap prevention, and NCR/CAPA opening gated strictly on quality/defect evidence. |
| **F. Cross-Domain Recovery (S14)** | Utilities + Energy + Workforce + EHS | Correlates multi-domain events into one case -> selects domain skills -> runs 12-stage LangGraph checkpoint workflow -> Safety Critic -> snapshot-bound approval -> Executor -> Impact Ledger & Track Record. |

## 5. Source Mappings, Custom Logic vs External Dependencies, & Unsupported Conditions
- **Inspect Live Contract Metadata**: Call `GET /api/v1/integrations/source-mappings` for full field-level schemas, timezone rules, quality flags, idempotency, authentication, missing-data behavior, and bounded CSV endpoints across all 8 sources (OPC UA/Historian, Energy Meters, MES, CMMS, HRMS Roster, Vendor VMS, EHS Permits/Panels, and Knowledge Manuals).
- **Custom Domain Stack vs External Dependencies**:
  - *Custom SmartPlant Logic*: FastAPI endpoints, 9 deterministic detection Sentinels, cross-domain correlation coordinator, deterministic Workforce/Energy/Utilities/EHS engines, `SafetyCritic` & `ExecutionAuthorization`, `SkillRegistry` (19 versioned skills), counterfactual Impact Ledger, production/NCR/CAPA services, and outbound `edge/collector`.
  - *External Platform Dependencies*: PostgreSQL 16 (+ `pgvector` extension for SQL cosine similarity), LangGraph + `PostgresSaver` checkpoints, Google OR-Tools CP-SAT optimization solvers, pypdf text extraction, and customer-configured Domo AI Services.
- **Known Unsupported Conditions**: Encrypted or image/scanned-only PDFs (`PdfExtractionError`), OEE when availability/rated rate/good-scrap quality counts are missing (`oee=None`), live M&V without customer-agreed baselines, live HRMS roster CSV uploads under demo auth (`403`), single-node per-event correlated worker throughput above ~1.5 events/s (`target_200_eps_met=false` under burst case-lock serialization), and native Windows PostgreSQL lacking OS `pgvector` binaries (explicitly uses `degraded_jsonb_hybrid`).

## 6. Portal Roles & Native PostgreSQL Startup
- **Plant Admin / Technical Manager** (`Plant Manager`): plant configuration, policies/thresholds, compliance review, approvals, verified outcomes.
- **HR / Workforce Coordinator** (`Workforce Coordinator`): absences, skills/certifications, internal/vendor staffing evaluation, workforce approvals.
- **Plant / Line Supervisor** (`Production Line Supervisor`): production/utility/energy/maintenance follow-up, EHS reporting, recovery verification. General roles never grant automatic EHS hazard clearance or PLC/SCADA control.
- **Native PostgreSQL Startup**: Provision roles (`scripts/postgres/provision_runtime_roles.sql`), run `alembic upgrade head` as `smartplant_migrator`, start API (`PROCESS_ROLE=web`) with `smartplant_api` and worker (`PROCESS_ROLE=worker`) with `smartplant_worker`, keeping `AUTH_MODE=oidc` and `ALLOW_DEMO_AUTH=false` outside local/test environments.

## 7. Live Validation Blockers (Customer Environment Required)
- Customer Domo instance URL, authorized developer token, model quota verification, and live `allow_llm=True` latency/repair benchmark.
- Customer OIDC IdP (`OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_JWKS_URL`) and identity-to-plant entitlements.
- Read-only factory OT/IT connectors (OPC UA gateway, MES webhook, CMMS REST endpoint, HRMS/VMS feed, and fire-panel gateway).
