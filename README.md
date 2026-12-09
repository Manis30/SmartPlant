# SmartPlant AI

SmartPlant AI is an advisory manufacturing operations demo. It brings Utilities, Energy, Workforce, and EHS signals into one case workflow, recommends next actions, routes restricted actions for human approval, and tracks recovery evidence and estimated business impact.

> **Synthetic demo only.** Plant topology, telemetry, orders, employee rosters, safety reports, and savings are generated demonstration data. The application does not connect to live plant equipment and never writes to PLC, SCADA, interlocks, or certified emergency systems. The role switch is also a demo mechanism, not production authentication.

## What the application does

- Uses deterministic rules and data-quality checks for incident detection, correlation, impact estimates, workforce eligibility, recovery verification, and energy measurement and verification.
- Routes each event to relevant domain agents and keeps findings, actions, approvals, and an append-only case timeline together.
- Requires human approval for restricted operational actions. It can escalate overdue acknowledgement and approval timers.
- Uses Domo AI only for optional, evidence-grounded narrative text. Detection, decisions, calculations, and approvals remain deterministic. If Domo is unavailable or not configured, the app uses deterministic text.
- Provides a scenario replay lab, operations board, incident workspace, action queue, workforce and EHS views, energy follow-up, recovery checks, and shift handover.

## Architecture

```text
React + TypeScript + Vite
          │ HTTP + Server-Sent Events
          ▼
FastAPI ── LangGraph selective router ── deterministic domain agents
          │
          ├── PostgreSQL + SQLAlchemy + Alembic
          └── Optional Domo AI narrative client
```

The source is organized as follows:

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
