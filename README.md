# SmartPlant AI

SmartPlant AI is an integrated manufacturing operations coordination system for Utilities, Energy, Workforce, and EHS. Domain agents correlate live or synthetic plant signals into operational cases, coordinate prerequisite-aware recovery actions with human approval where required, and verify outcomes against follow-through evidence and measured impact.

> **Synthetic development default; advisory live-data path available.** Seeded topology, telemetry, orders, rosters, safety reports, and savings are generated demo data. An optional read-only OPC UA connector can ingest configured live measurements; the application never writes to PLC, SCADA, interlocks, or certified emergency systems. The role switch is a demo mechanism, not production authentication.

```text
React + TypeScript + Vite
          │ HTTP + Server-Sent Events (LiveStreamOutbox + LISTEN/NOTIFY)
          ▼
FastAPI ── explicit domain router ── deterministic domain agents
          │                                       │
          ├── PostgreSQL + SQLAlchemy + Alembic   └── Separate Worker CLI (`app.worker`)
          └── Optional Domo AI narrative client
```

```
d:\smartplant\
├── .env.example              # Environment template (placeholders only)
├── docker-compose.yml        # Local PostgreSQL 16 service
├── .github/workflows/ci.yml  # Backend pytest + frontend Vite build CI
├── .gitignore                # Excludes .env, .pgdata, venv, node_modules, dist
├── backend/
│   ├── alembic/              # SQLAlchemy 2 + Alembic PostgreSQL migrations
│   ├── UI_DATA_HANDOFF.md    # Backend API contracts (workforce analytics, attrition, vendor supply)
│   ├── app/
│   │   ├── adapters/         # Typed OT/IT integration Protocols (Historian, MES, CMMS, Workforce, EHS) + synthetic mocks
│   │   ├── api/v1/           # FastAPI endpoints + SSE live stream (/api/v1/live/stream) + /auth/* + /health & /ready
│   │   ├── core/             # Config (Pydantic Settings), structured JSON logging, UTC/plant-local time, OIDC/JWT & demo auth
│   │   ├── db/               # SQLAlchemy 2 engine & session
│   │   ├── models/           # Multi-plant, telemetry, cases, append-only events, recommendations, M&V, workforce, EHS, entitlements
│   │   ├── schemas/          # Pydantic request/response schemas
│   │   ├── seed/             # Synthetic plant profiles (PL-01 CNC INR/IST, PL-02 Stamping USD/CST, PL-03 Precision EUR/Europe-Berlin)
│   │   ├── worker.py         # Dedicated EventIngestJob worker CLI (multi-worker SKIP LOCKED)
│   │   └── services/
│   │       ├── agents/       # Deterministic domain engines (Utilities, Production Context, Energy, Workforce, EHS)
│   │       ├── config_service.py
│   │       ├── domo_client.py        # Bounded Domo AI client + deterministic fallback
│   │       ├── event_bus.py          # Durable LiveStreamOutbox + LISTEN/NOTIFY broadcaster + cursor retention
│   │       ├── event_ingest_queue.py # PostgreSQL-backed ingest queue & worker heartbeats
│   │       ├── recovery_coordinator.py # explicit agent routing, recommendations, ranking & value engine
│   │       └── replay_service.py     # Deterministic scenarios, SLA clock advancement, & live telemetry stream
│   └── tests/                # PostgreSQL-backed pytest suite
└── frontend/
    └── src/
        ├── components/       # Layout (plant switcher, live ticker, role switch), SSE context, Copilot drawer, shadcn/ui
        └── pages/            # Lazy-loaded React Router views for all 9 operator screens
```

## Key Product Capabilities
- **Four Configurable Domains in One Idempotent Pipeline**: Utilities, Energy, Workforce, and EHS enter one persistent `SourceEvent` → `IncidentCase` correlation workflow with dedupe suppression and append-only audit timelines.
- **Deterministic Core, Bounded Agent Recommendations & Optional LLM**:
  - Deterministic rules own safety thresholds, persistence, hysteresis, telemetry quality (`good`, `stale`, `missing`, `out_of_range`, `comms_loss`), asset dependency traversal, production order exposure, workforce eligibility, priority ranking, and M&V checks.
  - Cases compute structured recommendations (reason, evidence IDs, confidence, expected benefit, risks/constraints, owner, deadline, and approval gate) plus side-by-side recovery options compared.
  - Explicit tool allow-list permits automatic execution only for low-risk reversible digital tasks; staffing/overtime, schedule changes, equipment isolation, and repairs remain behind human approval.
  - Domo AI is optional for evidence-grounded narratives, handovers, and case-bound structured plan review. The planner can order only existing actions and identify bounded evidence categories; invalid or unavailable model output falls back to deterministic prerequisite-aware ordering. It cannot create, modify, execute, or approve work actions.
- **Multi-Plant Configurability**: Demonstrates `PL-01` (Discrete CNC Manufacturing, `INR`/`₹`, `Asia/Kolkata`), `PL-02` (Automotive Stamping, `USD`/`$`, `America/Chicago`), and `PL-03` (Precision Assembly, `EUR`/`€`, `Europe/Berlin`) isolated via `X-Plant-Id` / `plant_id` scoping and server-side entitlements. All three are explicitly synthetic development profiles; a real plant must be onboarded with its own topology, source identities, tariffs, baselines, and operating data.
- **Plant Value Tracking & Separate M&V**: Tracks open financial exposure, MTTA, MTTR, estimated downtime hours, SEC intensity, action completion %, and verification pass rate separately from Energy M&V verified vs. pending savings.
- **Workforce Analytics & Staffing-Risk Intelligence**: SQL-aggregated headcount (direct vs. contractor across 5 synthetic vendors per plant), dated planned/unplanned absences, dated attrition trends with explicit denominators, line/shift coverage gaps, and deterministic staffing-risk recommendations (`GET /api/v1/workforce/analytics`, documented in `backend/UI_DATA_HANDOFF.md`). Gender is not used in eligibility/ranking decisions.
- **Real-Time Synthetic Ticker & OT/IT Adapter Contracts**: Toggle continuous simulated telemetry ticks (`POST /api/v1/replay/live`) alongside 8 deterministic replay scenarios. Adapter contracts in `backend/app/adapters/contracts.py` define the boundaries required for real Historian/OPC-UA, MES, CMMS, HRMS, and EHS integration.
- **Live Operational Feeds**: Optional read-only OPC UA telemetry and timestamped MES line/order events enter the same source-event and recovery-verification path. External notification delivery is opt-in; synthetic development remains the default.
- **Three Plant Personas**: The app exposes Workforce Coordinator, Production Line Supervisor, and Plant Manager. OIDC legacy groups are normalized to these personas; System Administrator entitlements are disabled by the migration and must be re-provisioned through the trusted identity bootstrap. Historical audit actors and action-plan snapshots remain unchanged.
- **Live Workforce Onboarding**: OIDC-authenticated Workforce Coordinators and Plant Managers can import bounded VMS vendor and privacy-minimized employee roster CSVs into a non-synthetic plant. Import vendors first at `POST /api/v1/integrations/imports/workforce-vendors-csv` with `vendor_id,vendor_code,name,specialty,contract_headcount_cap,hourly_rate,sla_response_hours`; then employees at `/api/v1/integrations/imports/workforce-roster-csv` with `employee_id,role,department,shift_id,employment_type` and optional `line_id,vendor_id,active,weekly_off,ot_week_hours,hours_since_last_shift,skills,loto_valid_until`. Both validate references before writing, record file digests in the audit chain, and never deactivate records omitted from a file. Changed vendor capacity queues durable workforce reassessment events. Employee imports contain no names or demographics; absences and leave remain driven by workforce events. Overview and analytics report live-versus-synthetic roster counts so mixed migration data is visible.
- **Live Plant Master Data**: Plant Managers can provision live topology and connector references with `PUT /api/v1/integrations/master-data` (JSON, max 2 MiB). The payload accepts `zones`, `shifts`, `lines`, `assets`, `dependencies`, `sensors`, `orders`, `meters`, `tariffs`, and `line_baselines`, each bounded and validated against plant-owned IDs. Include shift windows before roster imports, site-measured line capacity (`required_crew`, `rated_uph`, `base_kw`, `standby_frac`, `uses_compressed_air`), and timestamped order snapshots (`completed_qty`, `status`, `due_utc`). New lines remain `unknown` until live operating-state data arrives; omitted rows are never deleted. Meter boundaries declare whether they support idle-load calculations and M&V; baseline and tariff values must be supplied in the plant's configured currency and energy units. The response and hash-chained audit record include inserted/updated counts and a payload digest. Provision master data before enabling OPC UA polling or sending MES events.
- **Tenant scope and configurable role checks**: After authentication, API database sessions apply the selected plant filter to ORM reads and reject ORM writes carrying another plant ID. The multi-plant worker remains deliberately unscoped and must include explicit plant predicates in its jobs. API approval, execution, and config gates consult that plant's `AppRolePermission` row while preserving the hard-coded segregation-of-duties restrictions.
- **Customer-agreed productivity baselines**: Master-data imports create or refresh baselines as `unreviewed`; this does not assert customer approval. A Plant Manager records an explicit attestation with `PUT /api/v1/config/lines/{line_id}/baseline/agreement`, including an evidence reference and effective date. `GET /api/v1/config` returns the agreement, evidence, actor, and dates. Synthetic profiles label baselines `synthetic_demo` and never claim customer agreement.
- **Live Data Readiness & Agent Evidence Gates**: `GET /api/v1/data-readiness` reports per-domain live evidence state (`ready`, `degraded`, `blocked`, or `unverified`) for Utilities, Energy, Production, Workforce, and EHS. Sensor freshness uses each mapped tag's staleness limit; energy M&V readiness requires fresh readings mapped to its configured meters; production readiness requires a recent, complete MES snapshot per line; workforce freshness uses the live roster audit timestamp and stale rosters block candidate eligibility. Fire-panel integrations can post connectivity-only pulses to `POST /api/v1/ehs/panel/heartbeat` with `panel_id,zone_id,reported_state,source_id,source_ts_utc,idempotency_key` and optional `source_sequence`; accepted states are `connected` and `communication_fault`. Heartbeats older than five minutes are rejected, and freshness never proves a zone is safe or clears a hazard. EHS readiness remains unverified until commissioned panel inventory coverage is confirmed. Live production impact and recovery claims require current, complete MES state, and energy idle-load estimates reject stale good-quality meter samples. Synthetic plants are labeled `synthetic_development`, never reported as live-ready.

## Production-Readiness Boundaries & Known Limitations
- **Synthetic Data & Authentication Boundary**: Seeded development telemetry, orders, rosters, and savings remain synthetic by default. Production can use the optional read-only OPC UA connector and authenticated domain event APIs; source, case, agent, evidence, action, and impact records carry synthetic/live provenance. The UI role switch (`X-Demo-Role` / `X-Demo-Actor` / untrusted `X-Plant-Id`) works **only** when `AUTH_MODE=demo` and `ALLOW_DEMO_AUTH=true` in non-production (`APP_ENV!=production`). Production deployments enforce `AUTH_MODE=oidc` with `ALLOW_DEMO_AUTH=false` (`app/core/security.py`), validating asymmetric JWKS-signed JWTs (`RS256`/`ES256`/`PS256`) and enforcing plant access from token entitlements and PostgreSQL `identity_plant_entitlements`.
- **Live Telemetry Ticker (Demo Single-Worker Boundary)**: The background asyncio ticker (`_live_stream_loop` in `backend/app/main.py`) runs in FastAPI only when `PROCESS_ROLE=all` (default) or `PROCESS_ROLE=web` with `ENABLE_LIVE_TICKER=true` on a single web instance. It never runs in `app.worker` (`PROCESS_ROLE=worker`), and uses a PostgreSQL transaction-level advisory lock (`pg_try_advisory_xact_lock`) to avoid duplicate concurrent ticks.
- **Process Separation & Role Matrix**:
  - `PROCESS_ROLE=all` (default local/demo mode): FastAPI runs with both the in-process `EventIngestJob` worker and live ticker enabled unless overridden.
  - `PROCESS_ROLE=web`: FastAPI disables the in-process worker and live ticker by default unless explicitly enabled via `ENABLE_IN_PROCESS_INGEST_WORKER=true` or `ENABLE_LIVE_TICKER=true`; production rejects these overrides so cross-plant jobs remain on the worker database role and the synthetic ticker stays disabled.
  - `PROCESS_ROLE=worker`: Runs only the dedicated `python -m app.worker` queue consumer (`SELECT ... FOR UPDATE SKIP LOCKED`) and never starts FastAPI or the live ticker. `ENABLE_IN_PROCESS_INGEST_WORKER` applies only to FastAPI, so setting `ENABLE_IN_PROCESS_INGEST_WORKER=false` alongside `PROCESS_ROLE=worker` is valid. Setting `PROCESS_ROLE=worker` with `ENABLE_LIVE_TICKER=true` is rejected as contradictory.
- **Advisory-Only Control Boundary**: Never writes to PLC, SCADA, safety interlocks, or certified emergency systems.
- **Value Summary Provenance**: `GET /api/v1/operations/value-summary` separates M&V-verified savings from pending estimates and includes calculation formulas, tariff basis, and evidence counts (`provenance.roi_claimed = false`).
- **EHS Boundary**: Human-reported incidents and read-only OIDC-authenticated fire-panel alarm/fault/supervisory events (`POST /api/v1/ehs/panel/events`) can open cases. Panel events never clear hazards or write to certified emergency systems; EHS closure still requires the human CAPA process. Continuous camera/CCTV surveillance is intentionally out of scope.
- **External Integrations**: Read-only OPC UA and authenticated MES/workforce/EHS event feeds are implemented. SmartPlant can onboard VMS vendors and workforce rosters through the documented CSV routes (raw UTF-8 CSV body; OIDC and live plant required), prepare CMMS drafts from action-bound-approved actions, and explicitly submit them once through a configured generic REST endpoint. Customer-specific HRMS streaming, production identity provisioning, and source credentials/endpoints still require site configuration (inspect contracts via `GET /api/v1/adapters/contracts`).
- **Machine Ingestion Identities**: Plant Managers using OIDC can create a live-plant, single-domain service credential with `POST /api/v1/integrations/service-accounts` (`source_domain`: `production`, `utilities`, `workforce`, or `ehs`). The returned `X-SmartPlant-Service-Token` value is shown once; only its SHA-256 digest is stored. Credentials are bound to one plant and one source domain and can call only their matching intake routes: production event/CSV, utility events, workforce events/roster CSV, and EHS panel events/heartbeats. List credentials with `GET /api/v1/integrations/service-accounts`, revoke with `DELETE /api/v1/integrations/service-accounts/{account_id}`, and rotate by creating a replacement then revoking the old token. They cannot authenticate to operator, approval, action-execution, or configuration routes.

- `backend/app/api/v1/`: FastAPI routes and SSE stream.
- `backend/app/services/agents/`: deterministic Utilities, Energy, Workforce, EHS, and production-context logic.
- `backend/app/services/recovery_coordinator.py`: cross-domain routing, case lifecycle, approvals, escalation, and verification.
- `backend/app/services/replay_service.py`: seeded scenarios and simulated time.
- `backend/app/seed/`: synthetic sample plant data and reset routines.
- `frontend/src/pages/`: operator screens.
- `backend/tests/`: PostgreSQL-backed API and workflow tests.

## Requirements

- Python 3.11 or newer
- Node.js 20 or newer
- PostgreSQL 16, or Docker Compose
- `uv` for Python dependency and environment management

## Run locally

### 1. Get the repository and configure environment

```powershell
git clone https://github.com/Manis30/SmartPlant.git
cd SmartPlant
cp .env.example .env
```

On Windows PowerShell, use `Copy-Item .env.example .env` for the copy step.

### 2. PostgreSQL & Migrations

Use Docker Compose (`docker compose up -d db`) or create a local `smartplant` database and run migrations:
```powershell
& "D:\postgresql\bin\createdb.exe" -h 127.0.0.1 -p 5432 -U postgres smartplant
cd d:\smartplant\backend
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\alembic.exe check
```

For an API and dedicated worker in containers, configure `.env` and set `SMARTPLANT_DOCKER_DATABASE_URL` to a PostgreSQL URL whose host is `db` (or use the local-development default):

```powershell
docker compose --profile app run --rm api alembic upgrade head
docker compose --profile app up --build -d
```

The backend image runs as a non-root user and includes the optional OPC UA client. The API binds to localhost on port 8000; the worker runs separately and reports health through its worker heartbeat. The default Compose command still starts only PostgreSQL.

Create and validate a PostgreSQL custom-format backup from a host with `pg_dump` and `pg_restore` installed:

```powershell
$env:DATABASE_URL = "postgresql+psycopg://postgres:password@127.0.0.1:5432/smartplant"
./scripts/backup-postgres.ps1 -BackupDirectory ./backups -RetentionDays 30
```

The script verifies the archive with `pg_restore --list`, removes only expired `smartplant-*.dump` files from the selected backup directory, and keeps credentials out of process arguments. Store backups on protected storage and exercise restore procedures before production use.

### 3. Run Backend API (FastAPI + Uvicorn)
```powershell
cd d:\smartplant\backend
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```
- Interactive OpenAPI Docs: `http://127.0.0.1:8000/docs`
- Health / Readiness / Worker Heartbeats: `http://127.0.0.1:8000/api/v1/health`, `/api/v1/ready`, `/api/v1/events/workers`, and `/api/v1/events/jobs`

### 3b. Run Dedicated EventIngestJob Worker (Independent of FastAPI)
For split web + worker deployments, set `PROCESS_ROLE=web` on the API server (disabling the in-process worker and live ticker unless explicitly enabled), and start one or more dedicated worker processes sharing `DATABASE_URL`:
```powershell
cd d:\smartplant\backend
$env:PROCESS_ROLE="worker"
$env:ENABLE_IN_PROCESS_INGEST_WORKER="false"  # optional/valid when sharing FastAPI config
.\.venv\Scripts\python.exe -m app.worker
```
- Optional flags: `--once` (drain ready/expired-lease jobs once and exit), `--healthcheck` (verify PostgreSQL connectivity and active worker heartbeat), and `--prune-outbox` (run one bounded, advisory-locked `live_stream_outbox` prune pass and exit).
- Key worker env vars: `DATABASE_URL`, `PROCESS_ROLE`, `WORKER_ID` (optional), `WORKER_CONCURRENCY` (1-32), `WORKER_POLL_INTERVAL_SECONDS` (0.1-60), `WORKER_BATCH_LIMIT` (1-100), `WORKER_LEASE_SECONDS` (15-3600, `>= WORKER_HEARTBEAT_INTERVAL_SECONDS`), `WORKER_MAX_ATTEMPTS` (1-20), `WORKER_SHUTDOWN_GRACE_SECONDS` (1-300), and `WORKER_HEARTBEAT_INTERVAL_SECONDS` (1-120).

### Read-only OPC UA connector

The OPC UA collector is opt-in; no connector is created for synthetic development plants. Install the optional `ot` extra (`pip install -e 'backend[ot]'`) to enable the `asyncua` client. Configure exact endpoint hosts in `OPCUA_ALLOWED_HOSTS`; production requires this allow-list and OPC UA `SignAndEncrypt`.

Configure a plant through `PUT /api/v1/integrations/connectors/opcua` with the endpoint, poll interval, OPC UA NodeIds mapped to existing `TagMapping` sensor IDs, and the **names** of environment variables holding certificate paths and optional user credentials. Secret values are not stored in PostgreSQL. Set those environment variables on every worker that may claim connector polls. The collector reads data values only, applies tag scale and engineering limits, preserves source timestamps and quality, and forwards rule-bearing readings into the same utilities agents and case workflow used by authenticated events. Synthetic replay refuses to overwrite a live-connected tag, and the development simulator skips it.

For an Ignition simulator or equivalent, use a dedicated synthetic plant and an OPC UA identity with read-only permissions. Map the actual NodeId for `Compressor1.Pressure` to the compressor's pressure sensor under that plant. Use `bar` and configure the sensor's warning bounds, hysteresis, and freshness limit. Set `sentinel_telemetry_persistence_seconds` for the plant and choose a poll interval that gives at least three distinct source timestamps over the persistence window. The server must provide a source timestamp and good OPC UA quality for each qualifying observation. Repeated reads of a cached value do not extend the window. A missing source timestamp or a future timestamp cannot support a case or recovery claim.

The worker stores OPC UA readings in `telemetry_readings` with the plant and asset IDs, source timestamp, value, unit, quality, connector identifier, mapping version, and plant provenance. On a sustained pressure breach the follow-through sweep emits `EQUIPMENT_ANOMALY_OPENED`, attaches the reading IDs and measurement window as evidence, and opens an advisory case or attaches to a related open case under the configured correlation window. For a connected tag, the sentinel uses readings from its current connector and mapping version. A normal reading alone does not close the case.

From an authorized plant-scoped database session, use the mapped sensor ID to inspect the last retained observations.

```sql
SELECT id, plant_id, asset_id, value, unit, quality_flag, ts_utc, source_system, is_synthetic
FROM telemetry_readings
WHERE plant_id = 'YOUR_PLANT_ID' AND sensor_id = 'YOUR_SENSOR_ID'
ORDER BY ts_utc DESC, id DESC
LIMIT 10;
```

Run `python -m pytest -q tests/test_opcua_pipeline.py` from `backend/` with the `dev` and `ot` extras and the API and worker URLs for a dedicated, migrated PostgreSQL test database. The test starts an encrypted loopback OPC UA simulator with temporary certificates and uses the real collector and follow-through sweep. For an Ignition rollout, verify the site's certificate trust, exact NodeId, observed timestamp cadence and quality, and worker-to-endpoint connectivity with the site team.

### OPC UA pilot acceptance

1. **Read-only Ignition connection.** Provision an isolated simulator plant and a read-only gateway account. Verify worker certificate trust and NodeId resolution. Confirm retained readings have the intended plant, asset, unit, source timestamp and synthetic provenance. [Ignition Docker setup and licensing](https://www.docs.inductiveautomation.com/docs/8.1/platform/docker-image)
2. **Evidence and deduplication.** Hold pressure below the configured threshold across three or more distinct, good-quality observations spanning the persistence window. Verify a single `EQUIPMENT_ANOMALY_OPENED` source event links to one advisory case and cites the retained reading IDs. Repeat a cached value, disconnect and reconnect, and confirm neither creates a second case. The local encrypted simulator test covers the cached value, bad quality, a future timestamp and disconnect.
3. **Four-domain recovery.** Run `python -m pytest -q tests/test_sim_scenarios.py::test_s14_full_four_domain_lifecycle_worker_crash_and_recovery`. This is a separate synthetic API scenario. It traces the Utilities, Energy, Workforce and EHS events to one case, checks the approval gate, runs authorized execution separately, and verifies that retries do not execute twice and the impact ledger is available.
4. **Site outcome.** Repeat the workflow on an approved pilot feed. Verify sustained recovery using the site's measurement window and review the source records and value stages in the impact ledger. Record the configuration, event and case IDs, and timestamps. The simulator results leave this site check open.

For bounded historian backfill, `POST /api/v1/integrations/imports/telemetry-csv` accepts `text/csv` with `source_id`, `source_ts_utc`, `idempotency_key`, `sensor_id`, `value`, and `quality_flag` columns (plus optional sequence/schema columns), up to 2 MB and 100 samples. Samples are queued through the durable utilities event worker with provenance and lateness checks. The importer refuses sensors already owned by an OPC UA connector; it is an import path, not a streaming connector.

Live utility intake requires a timestamp with a timezone and a stable source key. The worker stores queued readings after source key validation. Replay responses point to the original result and altered payloads receive a conflict. Utility persistence checks use elapsed time across consecutive good readings.

### Timestamped MES production context

Authenticated MES sources can post timestamped line state and order progress to `POST /api/v1/events/production`; bounded CSV files can use `POST /api/v1/integrations/imports/production-csv` (`Content-Type: text/csv`, at most 2 MB and 100 events). The envelope requires `source_id`, `source_sequence` when available, `source_ts_utc`, schema version, and a stable idempotency key. The API rejects events over 24 hours old or more than 30 seconds in the future, quarantines out-of-order stream sequences, and avoids applying a timestamp older than the last applied line state. Accepted running-state events re-run verification for open cases associated with the line. MES remains read-only from SmartPlant's perspective; no command is sent to production equipment. Development replay continues to control seeded synthetic lines and does not overwrite lines marked live.

### Teams delivery for follow-through notices

Follow-through and terminal ingest-failure notices remain visible in the in-app inbox. To deliver them to a shared Teams Workflow channel, set `ENABLE_EXTERNAL_NOTIFICATIONS=true`, set the exact approved host in `NOTIFICATION_ALLOWED_HOSTS` in production, and define a plant-specific webhook secret in both API and worker environments. Configure the secret **environment-variable name** with `PUT /api/v1/integrations/notifications/teams`; the webhook value is never stored in PostgreSQL. The worker records `queued`, `delivered`, `rejected`, `failed`, or `unknown` separately from human acknowledgement. A timeout or interrupted send is marked `unknown` and is not automatically retried, avoiding duplicate posts when the receiver may already have accepted the message. A 2xx response confirms webhook acceptance, not that an operator read or acknowledged it.

### CMMS work request drafts

After a restricted action is approved and assigned, a permitted executor calls `POST /api/v1/integrations/cmms/work-requests/{action_id}/draft` to create a durable review payload. A separate `POST /api/v1/integrations/cmms/work-requests/{action_id}/submit` explicitly queues that payload for the plant's generic REST endpoint. Configure `ENABLE_EXTERNAL_CMMS=true`, `CMMS_ALLOWED_HOSTS`, and `PUT /api/v1/integrations/cmms`; the bearer token is supplied through the named environment variable on both API and worker. Synthetic development actions are blocked from external submission. The worker sends the payload once with a stable idempotency key and never retries an ambiguous result. A permitted executor can use `POST /api/v1/integrations/cmms/work-requests/{action_id}/retry` only for a known-unsent failure, with a reason; unknown and rejected receipts cannot be retried. Request and receipt states appear in the case timeline and `GET /api/v1/integrations/cmms/work-requests`, which shows `prepared`, `queued`, `sending`, `accepted`, `rejected`, `failed`, and `unknown`. `accepted` means the endpoint returned 2xx; vendor-specific field mapping and proof that the CMMS created its work order still depend on the customer API contract.

### Audit integrity

Audit events are chained per plant with SHA-256 hashes over the actor, event, details, timestamp, and previous event hash. `GET /api/v1/audit/integrity` checks the complete selected-plant chain and reports the first invalid event ID without returning audit contents. This detects later edits or removals; production retention and access controls still protect the database and backups themselves.

### Cross-domain action ordering

Work actions can carry prerequisites. For utility incidents that need a workforce reassignment, the maintenance action records the assignment action as a prerequisite. The server blocks maintenance start/completion until the prerequisite is completed, returns prerequisite IDs in the case action payload, and includes them in the immutable approval snapshot.

`GET /api/v1/events/scheduled-jobs` exposes due rechecks and their lease/retry status. Case detail includes plant-scoped citations to similar closed cases, their completed action categories, and evidence IDs. This initial plant-memory implementation uses relational similarity (shared assets/lines/domain); it does not send historical case content to an LLM.
- **Outbox Retention & `resync_required`**: `live_stream_outbox` retains events per plant according to `OUTBOX_RETENTION_HOURS` (`1-720`, default `24`) and `OUTBOX_RETENTION_MAX_ROWS_PER_PLANT` (`100-500000`, default `5000`), pruned in bounded batches (`OUTBOX_PRUNE_BATCH_SIZE`, default `500`) every `OUTBOX_PRUNE_INTERVAL_SECONDS` (`10-3600`, default `300`) under a non-blocking PostgreSQL advisory lock (`pg_try_advisory_xact_lock`) without resetting the `BIGSERIAL` cursor sequence or deleting audit/evidence/case/source/job tables. If an SSE (`GET /api/v1/live/stream`) or REST (`GET /api/v1/live/events`) client presents a cursor older than the plant's retained `pruned_through_cursor`, the server emits an explicit `resync_required` event/response containing `earliest_available_cursor` and `latest_available_cursor` so the client knows to reload its full snapshot (e.g., `/api/v1/operations/board`) before resuming from `latest_available_cursor` rather than assuming complete delivery.

### 3c. Authentication (Generic OIDC/JWT, Plant Entitlements & SSE)
- **Demo Mode (`AUTH_MODE=demo`, `ALLOW_DEMO_AUTH=true`, `APP_ENV!=production`)**: Preserves `X-Demo-Role`, `X-Demo-Actor`, and `X-Plant-Id`/`plant_id` for local operator UI demos. `APP_ENV=production` rejects `AUTH_MODE=demo` or `ALLOW_DEMO_AUTH=true` at startup.
- **OIDC/JWT Mode (`AUTH_MODE=oidc`)**:
  - Validates `Authorization: Bearer <jwt>` signatures via bounded JWKS caching (`OIDC_JWKS_URL`, automatic rotation refresh on unknown `kid`), rejecting expired (`exp`), immature (`nbf`), bad-signature, wrong-issuer (`OIDC_ISSUER`), wrong-audience (`OIDC_AUDIENCE`), `alg=none`, or symmetric `HS*` tokens (`401`).
  - Resolves roles from `OIDC_ROLE_CLAIM` / `OIDC_ROLES_CLAIM` mapped via `OIDC_ROLE_MAPPING_JSON` to `Workforce Coordinator`, `Production Line Supervisor`, or `Plant Manager`. Supported legacy roles normalize to those personas; unknown or unmapped groups and ambiguous claims fail closed (`403`).
  - Enforces per-plant access from trusted `OIDC_PLANTS_CLAIM` and/or server-side PostgreSQL `identity_plant_entitlements` rows (`(issuer, subject, plant_id, role, is_active)`); arbitrary `X-Plant-Id` or `X-Demo-*` headers are never trusted to expand access or override identity.
  - Plant identity entitlements are provisioned by the trusted identity/bootstrap layer outside SmartPlant. The application consumes server-side issuer/subject/plant/role mappings and does not expose user or tenant provisioning routes.
  - Least-privilege & advisory boundaries remain enforced: authenticated identities still require persisted human `ApprovalRecord` sign-off for restricted actions and never gain PLC/SCADA control.
- **SSE Authentication Without Query Tokens**:
  - `GET /api/v1/live/stream` rejects URL query tokens (`?token=`, `?access_token=`, etc.) with `401`.
  - Browser clients can either call `POST /api/v1/auth/sse-session` with `Authorization: Bearer <jwt>` to receive an `HttpOnly; SameSite=Lax` cookie (`OIDC_SSE_COOKIE_NAME`, `Secure=true` in production, accepted only on `GET /api/v1/live/stream`, `/api/v1/live/events`, and `/api/v1/auth/me` so state-changing endpoints stay immune to cookie CSRF) for native `EventSource({ withCredentials: true })`, or connect via authenticated `fetch()` streaming with `Authorization: Bearer <jwt>` directly. Clear the cookie via `POST /api/v1/auth/logout`.

Set `DATABASE_URL` in `.env` to match your local PostgreSQL credentials. With the included Compose database, the default is:

```text
DATABASE_URL=postgresql+psycopg://postgres:smartplant_dev@127.0.0.1:5432/smartplant
```

The Compose password is for local development only. Do not reuse it in a deployed environment.

### 2. Start PostgreSQL

```bash
docker compose up -d db
```

Alternatively, create an empty PostgreSQL database named `smartplant` yourself and point `DATABASE_URL` at it.

### 3. Install backend dependencies, migrate, and start the API

```bash
cd backend
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

The API docs are at `http://127.0.0.1:8000/docs`; health endpoint is `http://127.0.0.1:8000/api/v1/health`.

### 4. Start the frontend

In a second terminal from the repository root:

```bash
cd frontend
npm ci
npm run dev
```
- Production build check: `npm run build`
- Operator UI: `http://localhost:5173` (proxies `/api` to `http://127.0.0.1:8000`)

Open `http://localhost:5173`. Vite proxies `/api` requests to the local FastAPI server.

### 5. Optional Domo AI narrative integration

The app works without a Domo token. To enable optional narrative generation, set these values in `.env` using credentials from your Domo developer account:

```text
DOMO_INSTANCE_URL=https://your-instance.domo.com
DOMO_DEVELOPER_TOKEN=your-token
DOMO_MODEL=domo.domo_ai.domogpt-large-v2.2:anthropic
```

Keep the token private and out of source control. Domo output is advisory and cannot make decisions or authorize actions. Authorized operations roles can request a case-bound plan review with `POST /api/v1/cases/{case_id}/plan-review`; the output is persisted in case context and the agent trace, and requires human review. In synthetic development or without Domo credentials, the same endpoint returns a deterministic sequence based on stored action prerequisites.

## Provision a live plant

After applying migrations, use the `smartplant_migrator` login with `MIGRATION_MODE=true` and run `python -m app.seed.provision_live_plant /path/to/site-profile.json` from `backend/`. The profile supplies the site's timezone, units, currency, overtime rate, priority weights, first Plant Manager's OIDC identity, and explicit permissions for the personas authorized at the site. Keep the profile outside source control. See the [live plant profile format](docs/LIVE_PLANT_PROVISIONING.md) for an example.

Use `GET /api/v1/data-readiness` to check site evidence and required numeric settings. Live evaluations that require a missing setting report the configuration key. Plan approval and executor policy still need to be configured for the site.

Live workforce decisions require a current observation of each worker’s rest and overtime, a configured skill definition, and a current certificate where the skill or asset requires it. Supply asset skill requirements through the plant master import and review the updated roster CSV contract in the API change log.

Case correlation uses the most recent accepted evidence within the plant's correlation window. The separate `reopen_window` controls when a new case can reference a closed case for the same asset.

Live EHS clearance requires a verified human identity distinct from the reporter, approver and recorded executors. A read-only panel communication fault or a heartbeat gap raises a connectivity notification. The notification requests site verification and does not represent hazard clearance.

The value summary uses null when a KPI has no denominator or an energy value lacks evidence. Live manual energy triggers open an assessment with M&V pending. Synthetic opportunities retain explicitly labelled scenario assumptions.

Live verification begins a hold window after the applicable checks and required actions pass. Configure `recovery_hold_seconds`, `recovery_max_observation_gap_seconds`, and `recovery_min_check_interval_seconds`. The case detail includes the latest window and its evidence. A telemetry gap blocks closure without consuming a repair retry.

## Verification

Operational identifiers use PostgreSQL sequences shared across plants. Rollbacks can leave gaps. During the sequence migration pause application writers and deploy the updated API and worker together before resuming writes.

Utility alarms identify exposed lines through asset dependencies. MES events supply observed production status and throughput. The line records the state source and observation time. Synthetic replays generate separate MES observations for simulated stops and restarts.

Run the backend suite against a dedicated PostgreSQL database whose name includes `test`. Provision the three runtime and migration logins as described below, then apply migrations with the migrator login. Pytest uses the API login for requests and the worker login for setup and background operations. The standalone web process leaves synthetic seeding to setup; local development with `PROCESS_ROLE=all` still seeds at startup.

```powershell
cd backend
$env:DATABASE_URL = "postgresql+psycopg://smartplant_migrator:<password>@127.0.0.1:5432/smartplant_test"
uv run alembic upgrade head
$env:SMARTPLANT_TEST_DATABASE_URL = "postgresql+psycopg://smartplant_api:<password>@127.0.0.1:5432/smartplant_test"
$env:SMARTPLANT_TEST_WORKER_DATABASE_URL = "postgresql+psycopg://smartplant_worker:<password>@127.0.0.1:5432/smartplant_test"
uv run pytest -q
```

Build the frontend:

```bash
cd frontend
npm ci
npm run build
```

GitHub Actions runs both checks on pushes and pull requests to `main`, with a disposable PostgreSQL service for backend tests.

## Production integration boundary

This repository provides a synthetic-default development environment and generic live-data integration paths; it is not a site-certified production deployment. Real deployments still need customer-specific OT/IT connector mapping (such as historian, MES, CMMS, HRMS/VMS, and EHS), identity bootstrap and credentials, plant data validation, monitoring and retention policies, and site safety review. Keep production actions behind the customer's approved control systems and human procedures.

PostgreSQL tenant row policies are enabled by Alembic migrations for plant-owned rows and records owned through a plant case, employee, or copilot session. Revision `d4a81f6c2e90` forces RLS on covered tables. The tenant-scoped policy path is limited to `smartplant_api`, `smartplant_worker`, and `smartplant_migrator` with a matching transaction-local plant scope; cross-plant worker access additionally requires both the `smartplant_worker` login and the transaction-local system-access flag. The no-op merge revision `e2b7c9041af3` joins that branch with the P0 schema changes. API connections cannot gain the worker path by setting a custom PostgreSQL variable. Production requires separate `PROCESS_ROLE=web`/`smartplant_api` and `PROCESS_ROLE=worker`/`smartplant_worker` processes; the production settings validator rejects the shared `all` process and mismatched database logins. Neither runtime role may be a superuser, table owner, or `BYPASSRLS` role. The migration login is `smartplant_migrator`, separate from both runtime logins. For production Alembic only, set `MIGRATION_MODE=true` and `DATABASE_URL` to the migration login in that command's environment; API and worker startup explicitly refuse migration mode. Local synthetic development keeps its existing `postgres` defaults and is not an RLS deployment proof.

### PostgreSQL role setup and upgrade path

For a new or existing database, create three distinct credentials in the deployment secret manager. Connect as a PostgreSQL administrator to the `smartplant` database and run `scripts/postgres/provision_runtime_roles.sql`, passing `migration_password`, `api_password`, and `worker_password` as protected `psql -v` variables. This provisions the fixed roles, removes superuser/`BYPASSRLS`/role-creation attributes, transfers existing non-extension public tables and sequences to `smartplant_migrator`, and grants runtime access on those objects plus default privileges for future Alembic objects. It intentionally does not change passwords for roles that already exist; rotate those through the database secret-management process. The script runs in a transaction and stops if it finds `PUBLIC CREATE` on the public schema. It also stops by default when `PUBLIC` has table/sequence privileges on non-extension relations. Inspect the affected grants and consumers; revoke grants that are no longer required, or pass `allow_existing_public_grants=true` only after reviewing and accepting the remaining access. The script does not automatically revoke any `PUBLIC` or named external grants, and it excludes extension-owned objects from ownership transfer and runtime grants. Review named-role ACLs separately, especially on the authentication directory tables (`plants`, `identity_plant_entitlements`, and `integration_service_accounts`).

For an existing installation, take and verify a database backup first, run the role-provisioning script while connected to that same database as an administrator/owner, then run Alembic with `MIGRATION_MODE=true` and `DATABASE_URL` set to the `smartplant_migrator` login. Set these only for the Alembic process, not in a shared application `.env`. After the reviewed migration reaches head, configure the API and worker with their distinct URLs. For Compose, use `SMARTPLANT_API_DATABASE_URL` and `SMARTPLANT_WORKER_DATABASE_URL`; leave them unset for the unchanged synthetic/demo defaults. Do not set the legacy shared `SMARTPLANT_DOCKER_DATABASE_URL` in production. Run migration commands separately from application startup; the migration owner is not an API/worker credential.

The tightening migration is deliberately irreversible through Alembic downgrade. Migrations that update tenant rows must set the intended plant scope in each transaction; the migration owner is subject to `FORCE ROW LEVEL SECURITY`. `plants` is scoped by its `id`; `identity_plant_entitlements` has a pre-scope verified issuer/subject lookup plus plant scope; `integration_service_accounts` has a pre-scope presented-token-prefix/digest lookup plus plant scope. These directory policies still require review of grants to named external roles. For deployment verification, query role flags, table ownership/RLS flags, and live connection identities, then run read-only isolation queries as each actual runtime login:

```sql
SELECT rolname, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb
FROM pg_roles
WHERE rolname IN ('smartplant_api', 'smartplant_worker', 'smartplant_migrator');

SELECT member.rolname, granted.rolname, pg_has_role(member.oid, granted.oid, 'MEMBER') AS can_assume_role
FROM pg_roles AS member CROSS JOIN pg_roles AS granted
WHERE member.rolname IN ('smartplant_api', 'smartplant_worker', 'smartplant_migrator')
  AND member.rolname <> granted.rolname
  AND pg_has_role(member.oid, granted.oid, 'MEMBER')
ORDER BY member.rolname, granted.rolname;

SELECT n.nspname AS schema_name, c.relname AS table_name,
       pg_get_userbyid(c.relowner) AS owner, c.relrowsecurity, c.relforcerowsecurity
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
ORDER BY c.relname;

SELECT grantee, table_name, privilege_type
FROM information_schema.role_table_grants
WHERE table_schema = 'public'
  AND grantee IN ('smartplant_api', 'smartplant_worker', 'smartplant_migrator', 'PUBLIC')
ORDER BY grantee, table_name, privilege_type;

SELECT tablename, policyname, permissive, roles, cmd, qual, with_check
FROM pg_policies
WHERE schemaname = 'public'
  AND (policyname LIKE 'plant_scope_%' OR policyname LIKE 'smartplant_role_guard_%')
ORDER BY tablename, policyname;

SELECT usename, application_name, client_addr
FROM pg_stat_activity
WHERE datname = current_database();
```

As `smartplant_api`, start a transaction, set the plant GUC to a known plant, and confirm rows for a different plant remain invisible; repeat with `smartplant.system_access='on'` and confirm the API still sees no other-plant rows. As `smartplant_worker`, confirm the flag off remains plant-scoped and the flag on enables the documented worker system path. Roll back each read-only transaction. This repository does not include deployment secrets/manifests, so actual role attributes, grants, owners, connections, and isolation remain deployment checks.
