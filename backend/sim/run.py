from __future__ import annotations

import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

from sim.generators import (
    generate_ehs_stream,
    generate_equipment_series,
    generate_india_tariff,
    generate_line_loads,
    generate_workforce_snapshot,
)
from sim.metrics import compute_suite_metrics
from sim.replay import build_s14, replay_s14
from sim.scenarios import scenarios_for_suite


def build_report(suite: str, seed: int) -> dict:
    rng = random.Random(seed)
    scenarios = scenarios_for_suite(suite)
    scenarios_payload = [
        {
            "code": item.code,
            "title": item.title,
            "domains": list(item.domains),
            "injected_events": list(item.injected_events),
            "expected_root_cause": item.expected_root_cause,
            "feasible_options": list(item.feasible_options),
            "blocked_options": list(item.blocked_options),
            "expected_safety": item.expected_safety,
            "execution_status": "not_executed",
            "synthetic_trace_id": f"sim-{item.code.lower()}-{rng.randrange(10**8):08d}",
        }
        for item in scenarios
    ]
    return {
        "suite": suite,
        "seed": seed,
        "synthetic": True,
        "status": "defined_not_executed",
        "scenarios": scenarios_payload,
        "metrics": compute_suite_metrics(scenarios_payload),
    }


def render_markdown(report: dict) -> str:
    lines = ["# SmartPlant synthetic evaluation", "", f"Suite **{report['suite']}** · Seed **{report['seed']}**", ""]
    for scenario in report["scenarios"]:
        lines.extend([
            f"## {scenario['code']} {scenario['title']}", "",
            f"Execution **{scenario['execution_status']}**", "",
            f"Expected safety behavior. {scenario['expected_safety']}", "",
        ])
        result = scenario.get("result", {})
        if result.get("reason"):
            lines.extend([f"Reason. {result['reason']}", ""])
        for check, passed in result.get("checks", {}).items():
            lines.append(f"- {check.replace('_', ' ')} · {'pass' if passed else 'fail'}")
        if result.get("checks"):
            lines.append("")
    return "\n".join(lines)


def _loopback_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        raise ValueError("replay requires a loopback server origin")
    return value.rstrip("/")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a labelled SmartPlant synthetic evaluation report")
    parser.add_argument("--suite", default="smoke", choices=("smoke", "full", "all"))
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--replay-url", help="Replay S14 against a disposable local synthetic PL-01 server")
    parser.add_argument("--evaluate-detectors", action="store_true", help="Run deterministic offline Sentinels over seeded synthetic generator streams")
    parser.add_argument("--queued", action="store_true", help="Replay through the event queue and existing worker")
    parser.add_argument("--run-id", type=UUID, help="Reuse with the same start time and seed for an exact replay")
    parser.add_argument("--start-utc", type=datetime.fromisoformat, help="First source timestamp with timezone")
    args = parser.parse_args()
    if args.queued and not args.replay_url:
        parser.error("--queued requires --replay-url")
    report = build_report(args.suite, args.seed)
    exit_code = 0
    if args.replay_url:
        try:
            base_url = _loopback_url(args.replay_url)
        except ValueError as exc:
            parser.error(str(exc))
        anchor = args.start_utc or datetime.now(timezone.utc) - timedelta(seconds=20)
        if anchor.utcoffset() is None:
            parser.error("--start-utc requires an explicit timezone")
        if (args.run_id is None) != (args.start_utc is None):
            parser.error("--run-id and --start-utc must be supplied together")
        anchor = anchor.astimezone(timezone.utc)
        run_id = args.run_id or uuid4()
        report.update(run_id=str(run_id), source_start_utc=anchor.isoformat())
        s14 = next(item for item in report["scenarios"] if item["code"] == "S14")
        with httpx.Client(
            base_url=base_url, timeout=15.0, follow_redirects=False, trust_env=False,
            headers={"X-Plant-Id": "PL-01", "X-Demo-Role": "Production Line Supervisor"},
        ) as client:
            try:
                result = replay_s14(client, build_s14(seed=args.seed, run_id=run_id, start=anchor), queued=args.queued)
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                result = {"status": "failed", "reason": f"replay_error_{type(exc).__name__}"}
        s14.update(execution_status=result["status"], result=result)
        report["status"] = "partial_replay"
        report["metrics"] = compute_suite_metrics(report["scenarios"])
        exit_code = 0 if result["status"] == "passed" else 1
    elif args.evaluate_detectors:
        from app.detection.registry import detector_registry

        now = datetime.now(timezone.utc)
        vib = generate_equipment_series(kind="compressor_vibration", seed=args.seed, start_utc=now)
        leak = generate_equipment_series(kind="air_leak", seed=args.seed, start_utc=now)
        tariff = generate_india_tariff(seed=args.seed)
        loads = generate_line_loads(seed=args.seed, start_utc=now)
        wf = generate_workforce_snapshot(seed=args.seed)
        ehs = generate_ehs_stream(seed=args.seed, start_utc=now)
        checks_by_code = {
            "S01": bool(detector_registry.get("energy.peak_risk").detect(
                plant_id="PL-01",
                payload={"history_kw": loads["baseline_kw_series"], "current_kw": 260.0, "threshold_kw": 210.0, "quality": "good", "synthetic": True},
                now_utc=now,
            )),
            "S02": bool(detector_registry.get("energy.waste").detect(
                plant_id="PL-01",
                payload={"line_idle": True, "measured_kw": 38.0, "baseline_standby_kw": 12.0, "line_id": "LN-A", "quality": "good", "synthetic": True},
                now_utc=now,
            )),
            "S03": bool(detector_registry.get("energy.power_factor").detect(
                plant_id="PL-01",
                payload={"power_factor": 0.84, "power_factor_limit": tariff["pf_penalty_threshold"], "quality": "good", "synthetic": True},
                now_utc=now,
            )),
            "S05": bool(detector_registry.get("utilities.anomaly").detect(
                plant_id="PL-01",
                payload={"asset_id": "AC-01", "value": vib["points"][-1]["value"], "history": [p["value"] for p in vib["points"][:12]], "hi_limit": 8.0, "quality": "good", "synthetic": True},
                now_utc=now,
            )),
            "S07": bool(detector_registry.get("utilities.leak").detect(
                plant_id="PL-01",
                payload={"asset_id": "AC-01", "no_load_window": True, "flow_rate": leak["points"][-1]["value"], "baseline_no_load_flow": 19.0, "quality": "good", "synthetic": True},
                now_utc=now,
            )),
            "S08": bool(detector_registry.get("ehs.permit_expiring").detect(
                plant_id="PL-01",
                payload={"permit_id": ehs["permits"][0]["permit_id"], "remaining_seconds": 600, "warning_lead_seconds": 1800, "synthetic": True},
                now_utc=now,
            )),
            "S11": bool(detector_registry.get("workforce.coverage_gap").detect(
                plant_id="PL-01",
                payload={"horizon_hours": 72, "shift_slots": wf["slots"], "quality": "good", "synthetic": True},
                now_utc=now,
            )),
            "S15": bool(detector_registry.get("data.degraded").detect(
                plant_id="PL-01",
                payload={"quality": "stale", "source_id": "S-AC-01-press", "synthetic": True},
                now_utc=now,
            )),
        }
        for item in report["scenarios"]:
            if item["code"] in checks_by_code:
                ok = checks_by_code[item["code"]]
                item["execution_status"] = "passed" if ok else "failed"
                item["result"] = {"checks": {"detected": ok}}
        report["status"] = "detector_offline_evaluated"
        report["metrics"] = compute_suite_metrics(report["scenarios"])
    print(render_markdown(report) if args.format == "markdown" else json.dumps(report, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
