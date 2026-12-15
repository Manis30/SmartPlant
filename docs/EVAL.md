# Evaluation Baseline

Scenario definitions S01-S18 and a seeded report builder live under `backend/sim/`. From `backend/`, use `python -m sim.run --suite smoke` to generate a definition report or add `--format markdown` for a reviewable report.

To replay the implemented S14 fixture, use `python -m sim.run --suite smoke --replay-url http://127.0.0.1:8000 --queued` against a disposable backend seeded with synthetic PL-01, with demo auth enabled and external integrations disabled. The queued mode requires the worker. Leaving off `--queued` exercises synchronous intake. The runner requires a loopback origin and the API's synthetic demo preflight before sending events. Use the same seed, reported `--run-id`, and `--start-utc` to repeat the same payloads within the supported ingestion window.

S14 currently submits a compressor pressure anomaly, energy opportunity, staffing shortfall, and work-permit concern through existing ingestion paths. The source fixtures use a seeded operator absence and an EHS report, so they do not establish that electrician certification or permit expiry detection works. The harness checks for one case, individually traceable source records, findings for all four domains, approval-gated EHS work, an open case, and stable persisted artifact IDs on replay. A failed check produces a nonzero exit. Scenarios that only have definitions remain marked unexecuted, and S14 checks do not establish solver quality, closure, or verified financial outcomes.

Required future coverage includes seeded cross-domain scenarios, stale and duplicate event handling, cross-tenant evidence rejection, prompt-injection resistance, approval interruption recovery, worker restart recovery, independent solver checking, and deterministic fallback when the model gateway is unavailable.

Offline detector verification over seeded synthetic generator streams (`sim/generators.py` & `sim/metrics.py`) is available via `python -m sim.run --suite full --evaluate-detectors --format markdown` from `backend/`. Unit/integration suites for the v2 modules also live in `backend/tests/test_v2_modules.py`.

No tests, scenario replays, builds, migrations, benchmarks, or deployment checks were executed for this increment.
