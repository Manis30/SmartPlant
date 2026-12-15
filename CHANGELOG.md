# SmartPlant changelog

## Unreleased

- Correlated energy and workforce findings now use deterministic evidence-based confidence and record the confidence basis in finding metrics.
- Workforce staffing-gap and reassessment findings now use evidence-based confidence with an explicit basis.
- Human-reported EHS findings now use evidence-backed confidence with an explicit basis.
- EHS clearance recommendations and approval-gated actions now inherit evidence-derived confidence.
- Workforce replacement actions and recovery priority now use current eligibility evidence for confidence.
- EHS case confidence and priority scoring now use recorded incident evidence.
- Workforce absence cases, priorities, and replacement actions now use source-event evidence confidence.
- Correlated maintenance staffing actions now use current roster freshness and eligibility confidence.
- Allow-listed digital recheck actions now use recommendation evidence confidence.
- Workforce change cases now use persisted source-event confidence.
- Workforce absence recommendations now fail closed on stale or unavailable live-roster confidence.
- Correlated workforce approval recommendations now use current roster evidence confidence.
- Equipment-recovery staffing recommendations now use current eligibility and roster freshness confidence.
- Workforce absence deployment recommendations now fail closed without a fresh eligible candidate.
- Workforce change alternatives now use evidence-derived confidence and mark unfilled gaps unavailable.

- Audit-integrity verification is now Plant Manager-only and paginated with a bounded query, preventing unbounded audit-history loading while preserving chain verification across pages.

- WP-11: record immutable, plant-scoped MES line transitions with optional good-unit, scrap, planned-stop, and stop-reason observations. Impact calculations use only attributable same-line stop/resume evidence.
- M&V with non-positive measured savings now records `Measured_NoSavings` instead of claiming verified benefit.
- Production impact now records monotonic MES good-unit output separately from estimated lost capacity; counter resets block the measured output value.
- Energy M&V now requires savings to exceed the configured `min_detectable_savings_kwh` threshold before reporting verified savings; live plants without this setting fail closed.
- Integration service accounts now require an explicit expiry, reject expired credentials, and record last use.
- Worker health diagnostics now expose bounded queue totals, pending jobs, dead letters, and expired leases.
- Recovery ranking now uses configurable absolute production, energy, and cost reference values instead of only comparing options within one case.
- Shift handovers can now be acknowledged once with issuer and subject identity, preserving an auditable receipt.
- Plants now persist an explicit `operating_mode` (`synthetic_development` or `live_evaluation`) and expose it in plant and adapter status responses.
- Added an auditable manual issue-report endpoint for plants without complete automated integrations. It records reports only and does not execute plant or HR actions.
- Added a bounded plant-scoped read endpoint for manual issue reports with identity and provenance fields.

- **WP-10** requires live recovery to pass a recorded hold window and throttles repeated MES verification.

- **WP-09** reports unavailable live energy estimates and empty KPI denominators as null. Synthetic assumptions remain labelled and separate from live values.

- **WP-08** binds EHS clearance to the specific report and requires an independent live clearer. The worker alerts once per panel connectivity outage.

- **WP-07** correlates cases by recent accepted evidence. A repeat on the same asset can link to a closed predecessor.

- **WP-06** evaluates live workforce rest, overtime and certificate expiry against current evidence and checks asset qualifications during approval and execution.

- **WP-05** adds explicit live plant provisioning, rejects missing numeric settings during evaluation, and lists missing configuration in plant readiness.

- **WP-04** adds permanent source key claims, utility burst bounds and server-clock freshness. Replayed utility requests reuse their original result without writing duplicate readings.

- **WP-03** allocates case, action, evidence, EHS, M&V, handover and alarm codes from PostgreSQL sequences shared across plants.

- **WP-02** preserves MES observations when utility alarms affect a line. Synthetic scenarios supply separate, labelled MES observations.

- **WP-01** runs HTTP tests as the API login and fixture and background operations as the worker. Database coverage checks inspect forced row security on tenant tables.
- **WP-00** added the [backend API change log](docs/API_CHANGES.md) so client developers can find contract changes and migration instructions starting from `5d7ceb9`.
- P2-A1: MES line observations are attributed to affected cases by plant, line, provenance, and bounded time without mutating case activity or verification windows.
- P2-A3: recovery running-state thresholds, R7 minimum, and synthetic idle-load fraction are now configuration keys with validated live-plant behavior.
- P2-A3: live intake freshness windows and future skew now use validated plant configuration; synthetic age offsets remain demo-only.
- P2-A4: added deterministic evidence-completeness confidence derivation with explicit confidence basis labels.
- Recovery verification windows now schedule an idempotent due-time check, so closure does not depend on another MES event arriving.
- P2-B1: plants now expose an explicit production evidence source mode (`mes`, `counter`, or `manual`) for readiness and pilot configuration.
- P2-B1: added two-person-confirmed manual production observations for plants without MES; observations remain advisory and cannot close a case directly.
- P2-B2: added read-only deterministic live-energy opportunity detection using configured SEC drift and explicit blocked reasons.
- P2-C3: added an opt-in token-protected Prometheus metrics endpoint with bounded worker and ingest queue gauges.
- Production readiness now rejects superuser, `BYPASSRLS`, or unknown database identities when `APP_ENV=production`.
- Added `docs/RUNBOOK.md` for runtime roles, migrations, backups, credentials, queue failures, recovery windows, panel outages, readiness gaps, and tenant-isolation verification.
- P2-D1: live utility sensors without an explicit configured rule definition now fail closed instead of using implicit code behavior.
- P2-D2: added an explicit live-plant employee analytics privacy switch, disabled by default for live plants.
- P2-D3: authentication now defaults to OIDC with demo authentication disabled; tests must opt into demo mode explicitly.
- P2-D3: added auditable service-account rotation with replacement lineage and a short overlap window.
