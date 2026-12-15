# SmartPlant AI v2 — Completion Tracker

Baseline audited commit: `d0df9c27b1e5774127d51d11b154837c500ae36d` (`main`)
Updated: 2026-12-15

## Final Verification Gate (`smartplant_test`)
Executed against local PostgreSQL 16 (`smartplant_test` provisioned via `scripts/postgres/provision_runtime_roles.sql` with separate `smartplant_migrator`, `smartplant_api`, and `smartplant_worker` runtime roles and forced RLS):

- **Database Schema & Migrations (`smartplant_migrator`)**:
  - `alembic check`: PASSED (`ALEMBIC_RC=0`, `No new upgrade operations detected`).
  - `f9b1e3d5c7a2_add_missing_model_indexes.py` + `env.py` LangGraph table exclusion verified through `upgrade -> downgrade c8d4e91f2a10 -> upgrade -> check` cleanly.
- **Lint & Type Checks (`backend/`)**:
  - `ruff check app tests sim`: PASSED (`All checks passed!`, `RUFF_RC=0`).
  - `mypy app sim --ignore-missing-imports`: PASSED (`Success: no issues found in 119 source files`, `MYPY_RC=0`).
- **Simulator & Evaluation Suite (`backend/sim/`)**:
  - `python -m sim.run --suite full --evaluate-detectors`: PASSED (`offline_evaluated_passed`, `18/18` scenarios passed, `34/34` checks passed, `detector_recall_measured: 1.0`, `SIM_RC=0`).
- **Backend Automated Tests (`backend/tests/`)**:
  - `pytest -q --ignore=tests/test_load_shift.py --ignore=tests/test_maintenance_optimization.py --ignore=tests/test_shift_cover.py`: PASSED (`86 passed, 13 warnings in 193.87s`, `PYTEST_RC=0`).
  - **Host Python Limitation**: `tests/test_load_shift.py`, `tests/test_maintenance_optimization.py`, and `tests/test_shift_cover.py` require `ortools==9.14.6206`, which has no PyPI wheel for host Python `3.15.2` and remains target-verified in Python `3.12` CI (`.github/workflows/ci.yml`).
  - **Local PostgreSQL Limitation**: `pg_available_extensions` on host native PostgreSQL 16 does not include the OS `vector` extension (`knowledge_chunks` stores embeddings in `JSONB` for cross-environment portability, while `docker-compose.yml` and `.github/workflows/ci.yml` use `pgvector/pgvector:pg16`).
  - **UI Boundary**: Zero frontend files were modified.

---

## Work Package Status Map (WP-00 through WP-18)

| WP | Title | Verified Status | Evidence & Notes |
|---|---|---|---|
| WP-00 | Foundation, DB Roles, CI & Baseline | **Implemented & Verified** | Separate `smartplant_migrator`, `smartplant_api`, `smartplant_worker` roles with forced RLS; `f9b1e3d5c7a2` additive index migration; `alembic check`, `ruff`, `mypy` (119 files), and `pytest` passing. |
| WP-01 | Domo LLM Gateway | **Implemented & Verified** | `app/llm/gateway.py`, `providers/domo.py`, `providers/json_fallback.py`, `langchain_domo.py`, `budgets.py`, `redaction.py`; direct `domo_client` calls restricted to gateway/provider layer; deterministic fallback verified across tests + S18. Live customer Domo instance/model quota requires live credentials. |
| WP-02 | Simulator & Executable Evaluation (S01–S18) | **Implemented & Verified** | `sim/scenarios.py`, `sim/generators.py`, `sim/replay.py`, `sim/run.py`, `sim/metrics.py`; all S01–S18 scenarios execute cleanly offline (`18/18`, `34/34` checks) and key API end-to-end replay scenarios (`S01`, `S05`, `S11`, `S14`, `S15`, `S16`, `S17`, `S18`) pass against FastAPI/Postgres in `test_sim_scenarios.py`. |
| WP-03 | Deterministic Detection Sentinels | **Implemented & Verified** | All 9 `Detector` protocol Sentinels registered in `app/detection/` (`energy.peak_risk`, `energy.waste`, `energy.power_factor`, `utilities.anomaly`, `utilities.leak`, `ehs.permit_expiring`, `workforce.cert_expiring`, `workforce.coverage_gap`, `data.degraded`); pure statistical fallback without external `ortools`/scipy compile constraints; unit + telemetry tests pass. |
| WP-04 | Durable LangGraph Case Supervisor | **Implemented & Verified** | All 12 nodes in `app/agentic/case_graph.py` (`ingest_correlate` -> `learn`) execute real domain logic with PostgreSQL `PostgresSaver` checkpoints (`supports_pipeline=False` safe sharing of worker transaction connection), advisory locking, bounded step/evidence metadata, stale-plan invalidation, `await_approval` interrupt/resume, and `AgentRunStep` persistence verified in `test_case_graph.py`. |
| WP-05 | Investigator & Knowledge Retrieval | **Implemented & Verified** | 12 read-only plant-scoped Pydantic tools (`tools.py`), `investigate_case_bounded`, `_validate_candidate_report` rejecting cross-tenant/unknown evidence IDs, unknown procedures, and ungrounded numerical claims (`investigation_unsupported_numerical_claim`), PDF text literal & Markdown ingestion (`knowledge_retrieval.py`), SHA-256 document/chunk checksums, `untrusted_data=True` framing verified in `test_phase5_v2.py`. |
| WP-06 | Mathematical Optimization (OR-Tools CP-SAT) | **Implemented (blocked locally on py3.15)** | Solvers (`load_shift.py`, `shift_cover.py`, `maintenance.py`) and independent `checker.py` integrated in `optimize` stage & API endpoints; 3 solver test files deferred to Python `3.12` CI due to missing `ortools==9.14.6206` Python `3.15` PyPI wheel. |
| WP-07 | Safety Critic & Compliance Gates | **Implemented & Verified** | Mandatory `critique_option` (`feasible` / `blocked` / `needs_review`) wired with live LOTO/permit freshness, dependency checks, working-hour/rest checks, `policy_version`, `rule_version`, and `evaluated_evidence_ids` verified in `test_safety_critic.py`. |
| WP-08 | Recovery Option Ranker | **Implemented & Verified** | `recovery_option_ranker.py` excludes blocked options from executable ranking while preserving explanation visibility. |
| WP-09 | Autonomy & Execution Authorization | **Implemented & Verified** | Strict `ExecutionAuthorization` Pydantic contract (`safety_critic.py`), kill switch (`autonomy_kill_switches`), action-bound `ApprovalRecord` + `_action_plan_snapshot_hash` tamper checks enforced in `record_work_action` and `case_graph.py`. |
| WP-10 | Recovery Verification & Windows | **Implemented & Verified** | `recovery_windows.py` and verification gates pass in `test_recovery_windows.py`. |
| WP-11 | Impact Ledger & Financial Provenance | **Implemented & Verified** | `impact_ledger.py` separates estimated vs measured vs verified values with source timestamps and double-count protection. |
| WP-12 | Action Catalogue & Followthrough | **Implemented & Verified** | Allow-listed digital tools, approval gates, kill-switch enforcement, and idempotent work actions pass across `test_smartplant.py` and `test_case_graph.py`. |
| WP-13 | Workforce Analytics, Attrition & Vendors | **Implemented & Verified** | Absence/attrition/vendor coverage and eligibility tests pass without demographic bias. |
| WP-14 | EHS Authority & Hazard Clearance | **Implemented & Verified** | Separation-of-duties and EHS clearance tests (`test_ehs_authority.py`, `test_ehs_assurance.py`) pass cleanly. |
| WP-15 | Energy Intelligence & Tariffs | **Implemented & Verified** | OLS regression baselines (`R^2`/`CV-RMSE` validity gates), ToD/EU tariffs, demand/PF charges, and reviewed-rule-gated Scope 2 CO2e verified in `test_phase5_v2.py`. |
| WP-16 | Edge Collector & Read-Only Adapters | **Implemented & Verified** | Outbound SQLite-buffered `edge/collector` and read-only adapter contracts tested in `test_v2_modules.py`; live plant OPC UA/MQTT/MES/SCADA/CMMS/HRMS connections require customer credentials and site networks. |
| WP-17 | Security, OIDC, RBAC & RLS Hardening | **Implemented & Verified** | Three portal roles + legacy aliases, OIDC/JWKS validation, and forced tenant RLS across API & worker roles verified in `test_database_roles.py` and `test_smartplant.py`. |
| WP-18 | Organizational Memory & Track Record | **Implemented & Verified** | `ActionTrackRecord`, `ShadowDecision`, `ProactiveBrief`, and `evaluate_promotion_eligibility` (never auto-promoting without sufficient track record) verified in `test_phase5_v2.py` and `case_graph.py` `learn` node. |
