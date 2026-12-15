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
