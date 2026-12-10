# SmartPlant AI

SmartPlant AI is an advisory manufacturing operations demo. It brings Utilities, Energy, Workforce, and EHS signals into one case workflow, recommends next actions, routes restricted actions for human approval, and tracks recovery evidence and estimated business impact.

> **Synthetic demo only.** Plant topology, telemetry, orders, employee rosters, safety reports, and savings are generated demonstration data. The application does not connect to live plant equipment and never writes to PLC, SCADA, interlocks, or certified emergency systems. The role switch is also a demo mechanism, not production authentication.

```text
React + TypeScript + Vite
          │ HTTP + Server-Sent Events (LiveStreamOutbox + LISTEN/NOTIFY)
          ▼
FastAPI ── LangGraph selective router ── deterministic domain agents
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
│   │   ├── seed/             # Idempotent multi-plant seeder (PL-01 CNC INR/IST & PL-02 Stamping USD/CST)
│   │   ├── worker.py         # Dedicated EventIngestJob worker CLI (multi-worker SKIP LOCKED)
│   │   └── services/
│   │       ├── agents/       # Deterministic domain engines (Utilities, Production Context, Energy, Workforce, EHS)
│   │       ├── config_service.py
│   │       ├── domo_client.py        # Bounded Domo AI client + deterministic fallback
│   │       ├── event_bus.py          # Durable LiveStreamOutbox + LISTEN/NOTIFY broadcaster + cursor retention
│   │       ├── event_ingest_queue.py # PostgreSQL-backed ingest queue & worker heartbeats
│   │       ├── recovery_coordinator.py # LangGraph selective agent router, recommendations, ranking & value engine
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
  - Domo AI is optional and used solely for evidence-grounded narratives and handover drafts, with deterministic fallback when Domo is unconfigured or unavailable.
- **Multi-Plant Configurability**: Demonstrates `PL-01` (Discrete CNC Manufacturing, `INR`/`₹`, `Asia/Kolkata`) and `PL-02` (Automotive Stamping, `USD`/`$`, `America/Chicago`) isolated via `X-Plant-Id` / `plant_id` scoping and server-side entitlements.
- **Plant Value Tracking & Separate M&V**: Tracks open financial exposure, MTTA, MTTR, estimated downtime hours, SEC intensity, action completion %, and verification pass rate separately from Energy M&V verified vs. pending savings.
- **Workforce Analytics & Staffing-Risk Intelligence**: SQL-aggregated headcount (direct vs. contractor across 5 synthetic vendors per plant), dated planned/unplanned absences, dated attrition trends with explicit denominators, line/shift coverage gaps, and deterministic staffing-risk recommendations (`GET /api/v1/workforce/analytics`, documented in `backend/UI_DATA_HANDOFF.md`). Gender is not used in eligibility/ranking decisions.
- **Real-Time Synthetic Ticker & OT/IT Adapter Contracts**: Toggle continuous simulated telemetry ticks (`POST /api/v1/replay/live`) alongside 8 deterministic replay scenarios. Adapter contracts in `backend/app/adapters/contracts.py` define the boundaries required for real Historian/OPC-UA, MES, CMMS, HRMS, and EHS integration.

## Production-Readiness Boundaries & Known Limitations
- **Synthetic Data & Authentication Boundary**: Telemetry, orders, rosters, and savings are synthetic. The UI role switch (`X-Demo-Role` / `X-Demo-Actor` / untrusted `X-Plant-Id`) works **only** when `AUTH_MODE=demo` and `ALLOW_DEMO_AUTH=true` in non-production (`APP_ENV!=production`). Production deployments enforce `AUTH_MODE=oidc` with `ALLOW_DEMO_AUTH=false` (`app/core/security.py`), validating asymmetric JWKS-signed JWTs (`RS256`/`ES256`/`PS256`) and enforcing plant access from token entitlements and PostgreSQL `identity_plant_entitlements`.
- **Live Telemetry Ticker (Demo Single-Worker Boundary)**: The background asyncio ticker (`_live_stream_loop` in `backend/app/main.py`) runs in FastAPI only when `PROCESS_ROLE=all` (default) or `PROCESS_ROLE=web` with `ENABLE_LIVE_TICKER=true` on a single web instance. It never runs in `app.worker` (`PROCESS_ROLE=worker`), and uses a PostgreSQL transaction-level advisory lock (`pg_try_advisory_xact_lock`) to avoid duplicate concurrent ticks.
- **Process Separation & Role Matrix**:
  - `PROCESS_ROLE=all` (default local/demo mode): FastAPI runs with both the in-process `EventIngestJob` worker and live ticker enabled unless overridden.
  - `PROCESS_ROLE=web`: FastAPI disables the in-process worker and live ticker by default unless explicitly enabled via `ENABLE_IN_PROCESS_INGEST_WORKER=true` or `ENABLE_LIVE_TICKER=true`.
  - `PROCESS_ROLE=worker`: Runs only the dedicated `python -m app.worker` queue consumer (`SELECT ... FOR UPDATE SKIP LOCKED`) and never starts FastAPI or the live ticker. `ENABLE_IN_PROCESS_INGEST_WORKER` applies only to FastAPI, so setting `ENABLE_IN_PROCESS_INGEST_WORKER=false` alongside `PROCESS_ROLE=worker` is valid. Setting `PROCESS_ROLE=worker` with `ENABLE_LIVE_TICKER=true` is rejected as contradictory.
- **Advisory-Only Control Boundary**: Never writes to PLC, SCADA, safety interlocks, or certified emergency systems.
- **Value Summary Provenance**: `GET /api/v1/operations/value-summary` separates M&V-verified savings from pending estimates and includes calculation formulas, tariff basis, and evidence counts (`provenance.roi_claimed = false`).
- **EHS Boundary**: Uses human-reported incidents and synthetic CAPA evidence only; continuous camera/CCTV surveillance is intentionally out of scope.
- **External Integrations Not Yet Live**: Read-only OPC-UA/Historian connectors, MES APIs, CMMS work-order APIs, HRMS rosters, and customer SSO require customer credentials and plant endpoints (currently served by `Synthetic*Adapter` implementations; inspect via `GET /api/v1/adapters/contracts`).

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

```bash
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
- **Outbox Retention & `resync_required`**: `live_stream_outbox` retains events per plant according to `OUTBOX_RETENTION_HOURS` (`1-720`, default `24`) and `OUTBOX_RETENTION_MAX_ROWS_PER_PLANT` (`100-500000`, default `5000`), pruned in bounded batches (`OUTBOX_PRUNE_BATCH_SIZE`, default `500`) every `OUTBOX_PRUNE_INTERVAL_SECONDS` (`10-3600`, default `300`) under a non-blocking PostgreSQL advisory lock (`pg_try_advisory_xact_lock`) without resetting the `BIGSERIAL` cursor sequence or deleting audit/evidence/case/source/job tables. If an SSE (`GET /api/v1/live/stream`) or REST (`GET /api/v1/live/events`) client presents a cursor older than the plant's retained `pruned_through_cursor`, the server emits an explicit `resync_required` event/response containing `earliest_available_cursor` and `latest_available_cursor` so the client knows to reload its full snapshot (e.g., `/api/v1/operations/board`) before resuming from `latest_available_cursor` rather than assuming complete delivery.

### 3c. Authentication (Generic OIDC/JWT, Plant Entitlements & SSE)
- **Demo Mode (`AUTH_MODE=demo`, `ALLOW_DEMO_AUTH=true`, `APP_ENV!=production`)**: Preserves `X-Demo-Role`, `X-Demo-Actor`, and `X-Plant-Id`/`plant_id` for local operator UI demos. `APP_ENV=production` rejects `AUTH_MODE=demo` or `ALLOW_DEMO_AUTH=true` at startup.
- **OIDC/JWT Mode (`AUTH_MODE=oidc`)**:
  - Validates `Authorization: Bearer <jwt>` signatures via bounded JWKS caching (`OIDC_JWKS_URL`, automatic rotation refresh on unknown `kid`), rejecting expired (`exp`), immature (`nbf`), bad-signature, wrong-issuer (`OIDC_ISSUER`), wrong-audience (`OIDC_AUDIENCE`), `alg=none`, or symmetric `HS*` tokens (`401`).
  - Resolves roles from `OIDC_ROLE_CLAIM` / `OIDC_ROLES_CLAIM` mapped via `OIDC_ROLE_MAPPING_JSON` to SmartPlant roles (`Shift Lead`, `Maintenance Lead`, `Energy Manager`, `Workforce Manager`, `EHS Officer`, `Department Manager`, `Plant Head`, `System Administrator`), failing closed (`403`) on unknown/unmapped roles, missing role claims, or conflicting multi-role claims.
  - Enforces per-plant access from trusted `OIDC_PLANTS_CLAIM` and/or server-side PostgreSQL `identity_plant_entitlements` rows (`(issuer, subject, plant_id, role, is_active)`); arbitrary `X-Plant-Id` or `X-Demo-*` headers are never trusted to expand access or override identity.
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

Keep the token private and out of source control. Domo output is advisory and cannot make decisions or authorize actions.

## Verification

Run the backend suite against a migrated PostgreSQL database:

```bash
cd backend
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

This repository is a synthetic customer-pitch demo, not a production plant deployment. Real deployments still need customer-specific OT/IT connectors (such as historian, MES, CMMS, and identity systems), plant mapping and data validation, role-based authentication, monitoring and retention policies, and safety review. Keep production actions behind the customer’s approved control systems and human procedures.
