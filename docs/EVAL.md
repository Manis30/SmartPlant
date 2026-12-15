# Evaluation Framework (WP-02)

Scenario definitions **S01–S18** and executable seeded evaluators live under `backend/sim/`.

## Suites & Commands

From `backend/`:

- **Definition Report (no side effects)**:
  `python -m sim.run --suite smoke` or `python -m sim.run --suite full --format markdown`
- **Offline Deterministic Evaluation (S01–S18 Sentinels, Redaction, Tenant Guard, LLM Outage Fallback)**:
  `python -m sim.run --suite smoke --evaluate-detectors`
  `python -m sim.run --suite full --evaluate-detectors`
- **End-to-End API / Worker Replay Evaluation (`PL-01` & `PL-02` isolation)**:
  `python -m sim.run --suite smoke --replay-url http://127.0.0.1:8000 [--queued]`
  `python -m sim.run --suite full --replay-url http://127.0.0.1:8000 [--queued]`

## Coverage Distinctions

- **Offline deterministic checks (`evaluation_mode="offline_deterministic"`)**: Validate all 9 registered statistical Sentinels (`detector_registry`), untrusted free-text projection/redaction (`S09`, `S16`), cross-plant tool denial & audit logging (`S17`), overtime/rest/certification filters (`S11`, `S12`, `S13`), EU/India tariff structures (`S01`, `S04`), and fail-closed `deterministic_fallback` during LLM outage (`S18`).
- **End-to-end API/Worker evaluations (`evaluation_mode="api_end_to_end"`)**: Route events through `/api/v1/events/utility`, `/api/v1/energy/trigger`, `/api/v1/workforce/absence`, `/api/v1/ehs/incidents`, and `/api/v1/cases/{id}` (plus `/api/v1/events/jobs/{id}` when `--queued` is used). Verifies idempotent correlation (`S14`), stale-telemetry rejection (`S15`), prompt-injection non-escalation (`S16`), cross-tenant HTTP isolation (`S17`), and approval-gated restrictions across all scenarios.
- All outputs remain explicitly labelled `is_synthetic=True` and do not represent live factory measurements or verified ROI.
