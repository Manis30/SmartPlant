# SmartPlant implementation plan addendum

## High-priority deployment finding: PostgreSQL RLS runtime-role bypass

**Finding:** PostgreSQL row-level security policies existed, but the checked-in Compose defaults used the `postgres` account for both API and worker connections. A superuser bypasses RLS, and a table owner bypasses it unless the table uses `FORCE ROW LEVEL SECURITY`. Migration `d4a81f6c2e90` now forces RLS on covered tenant tables, limits scoped access to the named SmartPlant database roles, and gates cross-plant system access on both the `smartplant_worker` database identity and its transaction-local flag. Production startup requires distinct API/worker process roles and matching database logins; production Alembic runs use an explicit migration-only mode that API and worker startup reject. The provisioning script separates migration ownership from runtime roles and stops for review when it finds `PUBLIC` privileges rather than revoking them silently. The actual deployed API and worker roles remain unverified because deployment secrets/manifests are not present in this checkout.

**Priority:** High (separate deployment-hardening phase; do not treat application predicates as proof that RLS is active).

### Deployment-hardening phase

1. Inspect the actual deployment manifests, secrets, and PostgreSQL role attributes used by API, worker, and migration processes. Record `rolsuper`, `rolbypassrls`, table ownership, grants, and connection targets for each.
2. Run tenant-isolation checks while connected as the actual API and worker runtime roles. Confirm neither runtime role is a superuser, table owner, or `BYPASSRLS` role.
3. Review migration `d4a81f6c2e90` against every tenant-owned table and ownership path in the deployed schema; document deliberate exclusions and check that no other permissive policy grants cross-plant access.
4. Run `scripts/postgres/provision_runtime_roles.sql` through the approved database-administration path, resolve any `PUBLIC` grants it reports, then verify migration ownership, grants, and `rolsuper`/`rolbypassrls` for all three roles.
5. Isolate API and worker credentials and verify the worker's transaction-local system-access path cannot be reached by API requests or leak between transactions.
6. Run tenant-isolation checks while connected as the actual production API and worker roles, then record evidence and repeat after rollout changes.

The directory tables `plants`, `identity_plant_entitlements`, and `integration_service_accounts` receive special RLS predicates for plant-ID, verified OIDC issuer/subject, and presented service-token prefix/digest lookups. Verify those predicates and grants to named external roles against the deployed schema.

## Synthetic and live evaluation configuration

Synthetic plants retain seeded demo action policies, including executor defaults. Live plants receive no synthetic policy defaults. Evaluation and execution paths must fail closed when a required live-plant action policy, approver role, executor role, or current approval binding is missing or stale.

## WP-01 database coverage

Backend CI provisions a disposable PostgreSQL database and runs Alembic as the migration owner. The isolation tests connect as the API and worker logins, exercise transaction-local plant scope, and check the database catalog for forced policies on direct and indirect tenant tables.

In a new Alembic revision, call `app.db.rls.force_tenant_rls(op.get_bind(), table, tenant_predicate)` after creating each tenant table. The predicate is SQL authored in the migration. Bind direct ownership to `NULLIF(current_setting('smartplant.plant_id', true), '')` and verify ownership through every tenant foreign key. A nullable link alone cannot establish ownership. See the backend verification section in the README for local test setup.

## WP-02 MES ownership

Accepted MES updates persist their source and observation timestamp with the line. Older line records have unknown provenance until a new observation arrives. A utility breach can identify exposed lines through dependencies. An observed stop or throughput reduction comes from production data. Demo replays publish explicitly synthetic stop and restart observations.

## WP-03 global codes

The migration initializes each sequence above the largest existing numeric suffix across all plants, with the original minimum for an empty table. It holds an exclusive lock on each affected table until commit and restores forced RLS before releasing those locks. The API and worker allocate codes with `nextval`; they need sequence usage privileges. Codes retain their existing prefixes and may contain gaps after a rollback.

## WP-04 event intake

Source keys are allocated per plant and domain. The migration gives the earliest accepted or stale-rejected historical row the claim and retains all other historical rows. Historical requests that cannot be matched to their retained payload digest return a conflict. Existing queued telemetry jobs retain their original pre-staged readings. New jobs persist readings during assessment after the key check.

## WP-07 case history

Open cases remain eligible for correlation while physically related, accepted evidence falls within the configured window. Activity timestamps move forward only and preserve synthetic or live provenance. The migration backfills activity from accepted source events. Cases without usable historical evidence use their opening time until a new event is linked.

A new case can link to the latest closed case for the same triggering asset within `reopen_window`. The foreign key requires that both cases belong to the same plant.

## WP-08 EHS authority and panel connectivity

The worker scans registered live panel heartbeats in bounded batches. A reported fault or a gap over five minutes produces one notification per outage. A connected pulse resets eligibility for a later outage. A site still needs to verify inventory completeness and operate its certified safety procedures.

The clearance route selects the action for the specific EHS report and checks the current approval and evidence. For live incidents it compares OIDC issuer and subject against the recorded reporter, approval decision, start and completion identities.

## WP-09 value availability

An operator's energy trigger creates a pending measurement record. Live avoidable idle energy needs a metered idle interval and comparable baseline. Until that evidence exists, estimated amounts remain unavailable. Historical live preliminary energy estimates and placeholder line power are invalidated by the migration. Verified historical M&V values are retained.

Plant value summaries filter by the selected plant and its data provenance. Ratios with no observations and aggregate energy values with no qualifying records remain null. The synthetic paths retain the labelled fixture calculations for comparison and replay.

## WP-10 live recovery hold

Passing the current checks opens a recorded window. A later verification checks fresh MES and utility histories inside the window, including sample gaps and relapses, alongside the current Workforce, EHS and action checks. Live Energy cases also require a completed measurement quality check. Cases remain open when history is missing or its bounded scan limit is exceeded. Confirmed relapse can enter the existing approval-aware retry flow.

The API checks live cases already in verification when MES supplies a new status and applies a per-case check interval. The database keeps the latest verification window and its evidence references. Additional case checks can come from subsequent source events or an authorized operator.
Recovery windows schedule a bounded `recovery_window_check` job at the target time. The worker invokes verification without requiring a new production event.
