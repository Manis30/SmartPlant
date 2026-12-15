# SmartPlant Operations Runbook

This runbook is for the platform operator and database administrator. SmartPlant remains advisory only. Do not use this runbook to bypass approval, safety, or plant-control procedures.

## 1. Runtime roles and startup order

1. Provision PostgreSQL roles with `scripts/postgres/provision_runtime_roles.sql`.
2. Run Alembic migrations as `smartplant_migrator`.
3. Start the API with `PROCESS_ROLE=web` and `DATABASE_URL` for `smartplant_api`.
4. Start the worker with `PROCESS_ROLE=worker` and the worker database URL.
5. Confirm `/api/v1/ready` returns ready.
6. In production, verify the active connection is `smartplant_api` or `smartplant_worker`, with `rolsuper=false` and `rolbypassrls=false`.

Never run the API or worker with the migration login or a PostgreSQL superuser.

## 2. Migration procedure

Take a verified backup before migration. Stop schema-changing deploys, run `alembic upgrade head` as `smartplant_migrator`, then restart API and worker processes. Check the single Alembic head and review `/api/v1/ready` before accepting traffic. Do not edit historic revisions.

## 3. Backup and restore

Use the repository backup scripts with credentials supplied through the environment, not command-line arguments. Store backups in protected customer-controlled storage. Test restore into an isolated database before a production restore. After restore, verify migrations, forced RLS, runtime-role grants, and cross-plant isolation.

## 4. Service credential rotation

Create a replacement service account with an explicit expiry, deploy the new token to the matching source connector, verify accepted ingestion, then revoke the old account. Tokens are shown once. Confirm `last_used_at_utc` and expiry in the service-account listing. Never place tokens in source control or logs.

## 5. Queue and dead-letter handling

Use `GET /api/v1/events/workers` and the protected metrics endpoint to inspect pending jobs, dead letters, expired leases, and worker heartbeats. Inspect the sanitized job record and error category. Correct the source or configuration before retrying. Do not replay a conflicting idempotency key with a changed payload. A terminal failure must not be manually changed to success.

## 6. Stuck recovery windows

Inspect the case verification response and the recovery-window checks. The common blockers are stale evidence, observation gaps, poor quality, insufficient observations, and relapse. Restore the configured source feed or correct plant configuration, then allow the bounded scheduled verification check to run. Do not mark an action complete or close a case to bypass a failed verification window.

## 7. Fire-panel connectivity outage

Treat panel connectivity as an EHS operational issue, not proof that the zone is safe. Confirm the panel vendor or site network status, notify the plant EHS authority, and follow the plant’s emergency procedure. SmartPlant does not clear the hazard automatically. A fresh heartbeat and authenticated human clearance are required.

## 8. Readiness gaps

Use `GET /api/v1/data-readiness` and `/api/v1/ready`. For a live plant, resolve missing currency, units, thresholds, baselines, tariffs, workforce rules, source credentials, approval policy, and evidence freshness before enabling live evaluation. Missing configuration is expected to block the affected workflow.

## 9. Tenant isolation checks

The DBA must verify `rolsuper`, `rolbypassrls`, table ownership, grants, default privileges, forced RLS on every tenant table, and cross-plant read/write isolation using the API and worker roles. Do not treat ORM filters or a successful migration as proof of deployed isolation.

## 10. Incident escalation

Escalate safety incidents to the plant EHS authority immediately. Escalate database isolation failures to the DBA and stop live evaluation. Escalate repeated worker failures, dead-letter growth, or stale verification windows to the platform owner. Preserve source IDs, case IDs, timestamps, error categories, and audit records in the incident ticket.

## 11. Domo advisory budgets

Configure `DOMO_PLANT_DAILY_TOKEN_BUDGET` and `DOMO_CASE_DAILY_TOKEN_BUDGET` for the intended use and provider account. Setting either to zero disables calls within its scope. The case limit applies to case-bound operations. The advisory gateway requires the migrated `llm_budget_windows` table when Domo credentials are configured. Budget accounting uses UTC with separate counters for synthetic and live evidence.

The migration graph includes `95f3f1e` as a compatibility predecessor with no schema operations. For upgrades from populated historical databases, verify the older `plants` backfills under the migration owner. The operating-mode, production-source, and workforce-analytics revisions update rows under forced RLS. An unscoped migration owner cannot backfill those rows using the current policy. Validate the upgrade in a disposable copy before deploying.

## 12. Durable case graph

Migration `e917dc627b40` provisions the pinned LangGraph checkpoint tables. Enable `agentic_runtime` with numeric value `1` in the plant's threshold configuration after the migration and with the dedicated `smartplant_worker` login. The worker sets the plant scope before checkpoint access. Alembic owns the schema. Do not run the provider's checkpoint setup separately. When changing LangGraph or the saver version, compare the upstream schema with the repository migration and verify checkpoint compatibility before rollout.

The worker consumes `case_graph` scheduled jobs with the existing retry and lease logic. Checkpoints, traces, and job completion share a transaction. Graph evidence and observation state are read-only projections of the existing case workflow. Inspect case agent traces for the job and node outcomes.

## 13. Autonomy kill switch, compliance review & edge buffer recovery

- **Kill Switch**: Use `POST /api/v1/autonomy/kill-switch` (`Plant Manager` role) with `scope_type` (`plant`, `domain`, or `action_kind`) to halt automatic execution immediately without restarting workers.
- **Compliance Packs**: Install `india` or `eu` skeletons (`parameters=null`, `status=draft`) and activate each rule via `POST /api/v1/compliance/rules/{rule_code}/review` with reviewed site values and an explicit `source_ref`. Never allow unreviewed defaults in live paths.
- **Edge Collector & Pilot**: Deploy `edge/collector/` strictly outbound using `X-Service-Token`; disconnected telemetry buffers in local SQLite WAL (`>= 1h`) and flushes with idempotency keys once HTTPS connectivity recovers. Track 30-day shadow evaluation metrics via `GET /api/v1/pilot/report-30d` (see `docs/PILOT_ONBOARDING.md` and `docs/THREAT_MODEL.md`).
