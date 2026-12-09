# SmartPlant AI — Agentic Manufacturing Operations (Synthetic Demo)

> **Advisory-Only · Synthetic Data Disclaimer**: All plant topology, telemetry readings, production orders, employee rosters, safety incidents, and energy savings in this repository are **synthetic** demonstration data. SmartPlant AI operates strictly in **Advisory Mode** and never writes to PLC, SCADA, interlocks, or certified fire/emergency systems.

## Architecture & Project Structure

```
d:\smartplant\
├── .env.example              # Environment template (placeholders only)
├── .gitignore                # Excludes .env, .pgdata, venv, node_modules, dist
├── backend/
│   ├── alembic/              # SQLAlchemy 2 + Alembic PostgreSQL migrations
│   ├── app/
│   │   ├── api/v1/           # FastAPI endpoints + SSE live stream (/api/v1/live/stream)
│   │   ├── core/             # Config (Pydantic Settings), UTC/plant-local time, role security
│   │   ├── db/               # SQLAlchemy 2 engine & session
│   │   ├── models/           # Configurable plant, telemetry, cases, append-only events, M&V, workforce, EHS
│   │   ├── schemas/          # Pydantic request/response schemas
│   │   ├── seed/             # Self-contained synthetic seed JSON + idempotent seeder
│   │   └── services/
│   │       ├── agents/       # Deterministic domain engines (Utilities, Production Context, Energy, Workforce, EHS)
│   │       ├── config_service.py
│   │       ├── domo_client.py        # Bounded Domo AI client + deterministic fallback
│   │       ├── event_bus.py          # SSE pub/sub broadcaster
│   │       ├── recovery_coordinator.py # LangGraph selective agent router, priority ranker, case engine
│   │       └── replay_service.py     # Deterministic scenario & replay controller
│   └── tests/                # Focused pytest suite
└── frontend/
    └── src/
        ├── components/       # Layout, SSE context, Advisory Copilot drawer, shadcn/ui primitives
        └── pages/            # Lazy-loaded React Router views for all 9 operator screens
```

## Key Product Capabilities
- **Four Configurable Domains**: Utilities, Energy, Workforce, and EHS connected by one unified persistent case and recovery workflow.
- **Deterministic Core, Optional LLM**: Rules R1–R7, persistence, hysteresis, data-quality checks (`good`, `stale`, `missing`, `out_of_range`, `comms_loss`), asset dependency traversal, production order impact, priority ranking, workforce eligibility, and Energy M&V run deterministically in Python/PostgreSQL. Domo AI is used solely for optional evidence-grounded narratives and shift handover drafts, with deterministic fallback when Domo is unconfigured or unavailable.
- **Split Recovery & Energy M&V**: Utilities equipment recovery (20s stable good-quality readings) and production output resumption are verified separately; if pressure recovers while lines remain stopped, the case stays open and routes the next investigation. Energy M&V stays `Pending` or `Rejected` unless meter boundary, sample count, and data-quality checks pass.
- **Role-Based Governance**: Synthetic role switch (`Shift Lead`, `Maintenance Lead`, `Energy Manager`, `Workforce Manager`, `EHS Officer`, `Department Manager`, `Plant Head`, `System Administrator`) enforced by backend API checks (segregation of duties blocks `System Administrator` from approving/executing actions).

## Local Setup & Run Commands

### 1. Environment Configuration
Copy `.env.example` to `.env` and set your PostgreSQL URL and optional Domo settings:
```powershell
Copy-Item .env.example .env
```
Domo configuration (optional — never commit `.env` or expose `DOMO_DEVELOPER_TOKEN`):
- `DOMO_INSTANCE_URL=https://your-instance.domo.com`
- `DOMO_DEVELOPER_TOKEN=<your-token>`
- `DOMO_MODEL=domo.domo_ai.domogpt-large-v2.2:anthropic`

Without a Domo token, **100% of deterministic detection, correlation, impact ranking, approvals, action tracking, verification, Energy M&V, and replay scenarios work** using deterministic fallback narratives.

### 2. PostgreSQL & Migrations
Create the `smartplant` database on your local PostgreSQL installation (e.g., `127.0.0.1:5432`) and set `DATABASE_URL` in `.env`, then run migrations:
```powershell
& "D:\postgresql\bin\createdb.exe" -h 127.0.0.1 -p 5432 -U postgres smartplant
cd d:\smartplant\backend
.\.venv\Scripts\alembic.exe upgrade head
```

### 3. Run Backend API (FastAPI + Uvicorn)
```powershell
cd d:\smartplant\backend
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
```
- Interactive OpenAPI Docs: `http://127.0.0.1:8000/docs`
- Health Check: `http://127.0.0.1:8000/api/v1/health`

### 4. Run Frontend (React + TypeScript + Vite)
```powershell
cd d:\smartplant\frontend
npm install
npm run dev
```
- Operator UI: `http://localhost:5173` (proxies `/api` to `http://127.0.0.1:8000`)

### 5. Run Automated Tests
```powershell
cd d:\smartplant\backend
.\.venv\Scripts\pytest.exe -v
```
