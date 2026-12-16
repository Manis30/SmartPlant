# SmartPlant AI v2 — Completion Tracker

Repository HEAD SHA (at verification): `71b5a71bdc166c3fc6ef23d70ab6b3a1dbaa53eb` (`main`, with uncommitted local backend/doc changes)
Updated: 2026-12-16

## Status Taxonomy
- **Implemented**: Code exists in repository without verified execution proof for every branch.
- **Locally tested**: Exercised against local PostgreSQL 16 (`smartplant_test`) with separate `smartplant_migrator`, `smartplant_api`, and `smartplant_worker` roles under `APP_ENV=test` / synthetic fixtures.
- **CI verified**: Pending remote GitHub Actions CI run on current uncommitted changes.
- **Staging validated**: Not done (no staging environment in this workspace).
- **Live validated**: Not done (requires live customer Domo credentials, customer OIDC IdP, and live read-only factory OT/IT feeds).
- **Partial**: Core implementation exists, with explicitly tracked remaining items.
- **Blocked**: Blocked on external infrastructure or customer credentials.

---

## Verified Local Environment & Test Gate (`backend/.venv312`, CPython 3.12.16)
Provisioned isolated Python `3.12.16` via `uv` matching CI (`.github/workflows/ci.yml`) without altering global Python `3.15` (and added `[tool.setuptools.packages.find]` to `backend/pyproject.toml` + `pypdf>=5.0.0`):
- `alembic check` (`smartplant_migrator` on `smartplant_test`): **Locally tested — PASSED** (`ALEMBIC_RC=0`, `No new upgrade operations detected`).
- `ruff check app tests sim`: **Locally tested — PASSED** (`RUFF_RC=0`).
- `mypy app sim --ignore-missing-imports`: **Locally tested — PASSED** (`Success: no issues found in 124 source files`, `MYPY_RC=0`).
- `python -m sim.run --suite full --evaluate-detectors`: **Locally tested — PASSED** (`offline_evaluated_passed`, `18/18` scenarios, `34/34` checks, `detector_recall_measured: 1.0`, `SIM_RC=0`).
- `pytest -q` (ALL test files in `.venv312`, zero ignored files — includes `test_load_shift.py`, `test_maintenance_optimization.py`, `test_shift_cover.py` with `ortools==9.14.6206`): **Locally tested — PASSED** (`101 passed, 13 warnings in 180.85s`, `PYTEST312_RC=0`).
- **UI Boundary**: Verified clean (`git status --short frontend/` empty; zero frontend files modified).
- **Environment Notes**:
  - Native Windows PostgreSQL 16 on `127.0.0.1:5432` lacks the OS `vector` extension (`pg_available_extensions` has no `vector`), so `knowledge_retrieval.py` executes in explicitly flagged `degraded_jsonb_hybrid` / `degraded_lexical_only_incompatible_embeddings` modes locally while detecting `pgvector` when deployed on `pgvector/pgvector:pg16` (Docker Compose / CI).
  - Live Domo AI endpoints, live OIDC IdP, and live factory OPC UA / SCADA / MES / HRMS / CMMS connections are **Live validated: Not done**.

---

## P0 / P1 / P2 Work Package Tracker (Reconciled with WP-00 through WP-18)

| Track | Spec WP | Feature | Status | Verified Proof & Remaining Notes |
|---|---|---|---|---|
| P0.1 | WP-00 | Supported Python 3.12 Verification Environment & Baseline | **Locally tested** | `.venv312` (`Python 3.12.16`) passes `101/101` pytest (incl. all 3 OR-Tools solver suites), `ruff`, `mypy` (124 files), and `alembic check`. `CI verified: pending push`; `Staging validated: Not done`. |
| P0.2 | WP-04 / WP-05 | Dynamic Tool-Using Investigator Agent (`app/agentic/investigator.py`, `case_graph.py`, `followthrough.py`) | **Locally tested** | Domain/evidence-driven `select_investigation_tool_plan` (<= 8 calls, <= 60s), `perform_detached_investigation` using short independent read TXs per tool with zero DB transaction/lock during LLM I/O, `compute_case_version_token` stale-result discard, `calibrated_probability=False`, and ungrounded numeric/cross-tenant rejection verified in `test_case_graph.py` & `test_phase5_v2.py`. |
| P0.3 | WP-07 / WP-09 / WP-12 | Unified Authoritative Executor & Authorization (`app/agentic/executor.py`, `safety_critic.py`, `recovery_coordinator.py`) | **Locally tested** | Consolidated digital tool & action execution behind `executor.py` (`execute_authorized_action`, `execute_authorized_digital_tool`, `execute_case_graph_stage`); extended `ExecutionAuthorization` with `option_id`, `action_param_hash`, `autonomy_mode`, `expires_at_utc`, and `idempotency_key`; shadow-mode zero side-effect enforcement & expiry/tamper/idempotency tests pass in `test_safety_critic.py`. |
| P0.4 | WP-06 | Independent Optimization Validation (`app/optimization/*`, `staffing_optimization.py`, `case_graph.py`) | **Locally tested** | All 3 CP-SAT solvers (`load_shift`, `shift_cover`, `maintenance`) support `optimal`/`feasible`/`infeasible`/`timeout`/`unavailable`/`checker_rejected`; `case_graph` `optimize -> critique` independently verifies all 3 audit types (`check_load_schedule`, `check_coverage`, `check_maintenance_schedule`) and blocks corrupted solver outputs (`test_case_graph.py`). |
| P0.5 | WP-02 / WP-04 | Complete S14 End-to-End Lifecycle & Crash Recovery (`tests/test_sim_scenarios.py`, `case_graph.py`) | **Locally tested** | `test_s14_full_four_domain_lifecycle_worker_crash_and_recovery` verifies 4-domain ingestion -> unified correlation -> `run_case_graph` -> `await_approval` interrupt -> `already_checkpointed` replay -> API approvals -> crash-safe Executor idempotency -> resume -> Impact Ledger -> `learn` (`ActionTrackRecord` approval/execution/verification events). |
| P1.6 | WP-04 / Skills | Lightweight Versioned Manufacturing Skill Engine (`app/agentic/skills/`) | **Locally tested** | All 14 versioned skills registered with strict input/output/tool/capability/fallback/prompt-version metadata; wired into `case_graph` selection + `GET /api/v1/skills` & `POST /api/v1/skills/{id}/run`; tested in `test_phase5_v2.py`. |
| P1.7 | WP-05 | Production-Grade RAG (`app/services/knowledge_retrieval.py`, `v2_endpoints.py`) | **Locally tested** | Real `pypdf` page extraction + encrypted & scanned/blank PDF rejection (`PdfExtractionError`), doc/embedding governance metadata, incompatible vector space guard, `pgvector` SQL detection + explicit degraded mode labels (`test_phase5_v2.py`). |
| P1.8 | WP-04 / WP-14 | Cross-Domain RCA & Governed CAPA Workflows (`app/services/rca_capa.py`, `v2_endpoints.py`) | **Locally tested** | Consolidated RCA (`FiveWhyStep`, `CauseFactor`, confirmed vs hypothesized distinction, cross-domain dependencies) + governed `CapaDraft` (`GET /cases/{id}/rca`, `POST /cases/{id}/capa-draft`) tested in `test_phase5_v2.py`. |
| P1.9 | WP-16 / Config | Plant Onboarding & Capability-Specific Readiness (`app/services/data_readiness.py`) | **Locally tested** | `assess_capability_readiness` returns per-capability statuses (`Active`, `Degraded`, `Unsupported`, `Configuration required`, `Review required`), separating consumption monitoring from baselined `energy_savings_mv` and qualified replacement (`test_phase5_v2.py`). |
| P1.10 | WP-06 / WP-08 | Operational What-If Simulation & Ranker (`app/services/whatif_service.py`, `v2_endpoints.py`) | **Locally tested** | Read-only constrained comparison across energy load shift, maintenance window, and staffing cover (`POST /cases/{id}/whatif`) with independent checker, Safety Critic, `modelled_estimate_only=True`, and `can_execute_directly=False` tested in `test_phase5_v2.py`. |
| P1.11 | WP-15 / Proactive | Daily Plant Pulse (`app/services/proactive_workflows.py`) | **Locally tested** | `generate_daily_brief` enriched with shift/production/energy/maintenance/workforce/EHS/approval/overdue/verified/readiness data, metric provenance, and 3 role-specific summaries (`Plant Manager`, `Workforce Coordinator`, `Production Line Supervisor`), tested in `test_phase5_v2.py`. |
| P1.12 | WP-15 / Proactive | Weekly Operational Plan & Shift Handover (`proactive_workflows.py`, `recovery_coordinator.py`) | **Locally tested** | `generate_weekly_plan` integrates production schedules, tariffs, maintenance, staffing, permits, open actions, and governance notice alongside existing `ShiftHandover` routes (`test_phase5_v2.py`). |
| P1.13 | WP-11 / WP-15 | Counterfactual Impact Measurement (`app/services/impact_ledger.py`) | **Locally tested** | `serialize_case_impact_ledger` & `export_plant_impact_ledger` expose `counterfactual_tier`, `baseline_reference`, `confidence_basis`, and `double_count_key` deduplication (`test_phase5_v2.py`, `test_smartplant.py`). |
| P2.14 | WP-18 | Organizational Memory (`app/agentic/tools.py`) | **Locally tested** | `list_similar_cases_tool` returns closed same-provenance case plans, approved/failed actions, rejected approvals, and verified outcomes as advisory context (`test_phase5_v2.py`). |
| P2.15 | WP-18 | Configurable Earned Autonomy (`app/agentic/autonomy.py`) | **Locally tested** | Configurable `RuleThreshold` promotion thresholds (`autonomy_min_*`), unresolved hazard blocker, and explicit `synthetic_evaluation_insufficient_for_production_autonomy` guard (`test_phase5_v2.py`). |
| P2.16 | WP-02 / Eval | Integrated Evaluations (`sim/`, `tests/`) | **Locally tested** | Offline 18/18 (`detector_recall_measured=1.0`), API key scenarios (`S01,S05,S11,S14,S15,S16,S17,S18`), and 101/101 pytest pass locally. Worker 200 events/s sustained load benchmark & `allow_llm=True` live Domo >= 99% repair rate remain unmeasured locally without live Domo / dedicated load harness. |
| P2.17 | Docs / API | OpenAPI & Operational Documentation | **Locally tested** | Updated tracker (`V2_COMPLETION_TRACKER.md`); FastAPI OpenAPI automatically exposes `/skills`, `/skills/{skill_id}/run`, `/cases/{id}/rca`, `/cases/{id}/capa-draft`, `/cases/{id}/whatif`. |
| P2.18 | Security / RLS | Shadow-Pilot Readiness Validation | **Blocked** (live customer env) | PostgreSQL role separation (`smartplant_api`, `smartplant_worker`, `smartplant_migrator`) & forced RLS verified locally in `test_database_roles.py`; staging/live customer OIDC IdP, Domo quotas, and live factory connectors remain `Live validated: Not done`. |
