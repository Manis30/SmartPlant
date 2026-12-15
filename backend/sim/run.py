from __future__ import annotations

import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import httpx

from sim.metrics import compute_suite_metrics
from sim.replay import evaluate_offline_scenario, replay_scenario_api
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
            "expected_detection": item.expected_detection,
            "expected_evidence": list(item.expected_evidence),
            "feasible_options": list(item.feasible_options),
            "blocked_options": list(item.blocked_options),
            "expected_safety": item.expected_safety,
            "expected_verification": item.expected_verification,
            "evaluation_mode": "not_executed",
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
    lines = ["# SmartPlant synthetic evaluation", "", f"Suite **{report['suite']}** · Seed **{report['seed']}** · Status **{report['status']}**", ""]
    for scenario in report["scenarios"]:
        lines.extend([
            f"## {scenario['code']} {scenario['title']}", "",
            f"Execution **{scenario['execution_status']}** (`{scenario.get('evaluation_mode', 'not_executed')}`)", "",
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
    parser.add_argument("--replay-url", help="Replay selected scenarios against a disposable local synthetic server")
    parser.add_argument("--evaluate-detectors", action="store_true", help="Run offline deterministic evaluations over seeded S01–S18 fixtures")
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
        with httpx.Client(
            base_url=base_url, timeout=15.0, follow_redirects=False, trust_env=False,
            headers={"X-Plant-Id": "PL-01", "X-Demo-Role": "Production Line Supervisor"},
        ) as client:
            for idx, item in enumerate(report["scenarios"]):
                try:
                    scenario_run_id = uuid5(run_id, item["code"])
                    result = replay_scenario_api(
                        client,
                        item["code"],
                        seed=args.seed,
                        run_id=scenario_run_id,
                        start=anchor + timedelta(seconds=idx),
                        queued=args.queued,
                    )
                except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                    result = {"status": "failed", "evaluation_mode": "api_end_to_end", "reason": f"replay_error_{type(exc).__name__}", "checks": {}}
                item.update(
                    execution_status=result["status"],
                    evaluation_mode=result.get("evaluation_mode", "api_end_to_end"),
                    result=result,
                )
        report["metrics"] = compute_suite_metrics(report["scenarios"])
        report["status"] = "api_evaluated_passed" if report["metrics"]["failed_scenarios"] == 0 else "api_evaluated_failed"
        exit_code = 0 if report["metrics"]["failed_scenarios"] == 0 else 1

    elif args.evaluate_detectors:
        now = datetime.now(timezone.utc)
        for item in report["scenarios"]:
            result = evaluate_offline_scenario(item["code"], seed=args.seed, now_utc=now)
            item.update(
                execution_status=result["status"],
                evaluation_mode=result.get("evaluation_mode", "offline_deterministic"),
                result=result,
            )
        report["metrics"] = compute_suite_metrics(report["scenarios"])
        report["status"] = "offline_evaluated_passed" if report["metrics"]["failed_scenarios"] == 0 else "offline_evaluated_failed"
        exit_code = 0 if report["metrics"]["failed_scenarios"] == 0 else 1

    print(render_markdown(report) if args.format == "markdown" else json.dumps(report, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
