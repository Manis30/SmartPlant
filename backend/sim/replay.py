"""Run synthetic fixtures through the same API endpoints as operational events."""
from __future__ import annotations

import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx

_SUPERVISOR = "Production Line Supervisor"
_WORKFORCE = "Workforce Coordinator"
_DOMAINS = {"utilities", "energy", "workforce", "ehs"}


@dataclass(frozen=True)
class FixtureEvent:
    domain: str
    path: str
    role: str
    payload: dict[str, Any]


def build_s14(*, seed: int, run_id: UUID, start: datetime) -> tuple[FixtureEvent, ...]:
    """Build the seeded PL-01 fixture for the currently available ingestion contracts."""
    rng = random.Random(seed)
    drafts = (
        FixtureEvent("utilities", "/events/utility", _SUPERVISOR, {
            "sensor_id": "S-AC-01-press",
            "values": [round(value + rng.uniform(-0.02, 0.02), 3) for value in (4.62, 4.58, 4.54)],
            "quality_flag": "good",
        }),
        FixtureEvent("energy", "/energy/trigger", _SUPERVISOR, {
            "measure_type": "tou_shift", "asset_id": "AC-01", "line_id": "LN-A",
        }),
        FixtureEvent("workforce", "/workforce/absence", _WORKFORCE, {
            "employee_id": "E005", "reason": "Synthetic staffing shortfall during compressor incident",
            "source_system": "smartplant_sim",
        }),
        FixtureEvent("ehs", "/ehs/incidents", _SUPERVISOR, {
            "zone_id": "Z05", "incident_type": "Unsafe Condition", "severity": "High",
            "description": "Synthetic report of an unresolved work-permit concern near the compressor.",
        }),
    )
    return tuple(
        FixtureEvent(item.domain, item.path, item.role, {
            **item.payload,
            "source_id": f"smartplant-sim-s14-{run_id.hex}",
            "source_ts_utc": (start + timedelta(seconds=4 * index)).isoformat(),
            "source_sequence": index,
            "idempotency_key": f"sim-s14-{run_id.hex}-{item.domain}",
        })
        for index, item in enumerate(drafts)
    )


def _post_event(client: httpx.Client, event: FixtureEvent, *, queued: bool) -> tuple[int, str | None]:
    response = client.post(
        f"/api/v1{event.path}", headers={"X-Demo-Role": event.role},
        params={"async_mode": "true"} if queued else None, json=event.payload,
    )
    if response.status_code not in {200, 202}:
        return response.status_code, None
    result = response.json()
    if response.status_code == 202:
        job_id = str(UUID(result["job_id"]))
        deadline = time.monotonic() + 15
        while (remaining := deadline - time.monotonic()) > 0:
            job_response = client.get(f"/api/v1/events/jobs/{job_id}", timeout=min(remaining, 3))
            job_response.raise_for_status()
            job = job_response.json()
            if job["status"] == "succeeded":
                return 202, job.get("case_id")
            if job["status"] in {"failed_terminal", "conflict_rejected"}:
                return 202, None
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        return 202, None
    case_id = (result.get("case_id") or result.get("id")) if isinstance(result, dict) else None
    return response.status_code, case_id if isinstance(case_id, str) else None


def _snapshot(client: httpx.Client, case_ids: set[str]) -> dict[str, dict[str, Any]]:
    snapshots = {}
    for case_id in sorted(case_ids):
        # Only server-generated UUIDs can be used to construct a case route.
        UUID(case_id)
        response = client.get(f"/api/v1/cases/{case_id}")
        response.raise_for_status()
        case = response.json()
        if case.get("id") != case_id or case.get("is_synthetic") is not True:
            raise ValueError("case response does not match the synthetic fixture")
        snapshots[case_id] = case
    return snapshots


def _signature(snapshots: dict[str, dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    keys = {"actions": "id", "approvals": "id", "findings": "id", "recommendations": "id", "evidence": "evidence_code"}
    return {
        case_id: {group: sorted(str(row[key]) for row in case[group]) for group, key in keys.items()}
        for case_id, case in snapshots.items()
    }


def _source_ids(
    client: httpx.Client, events: tuple[FixtureEvent, ...], results: list[tuple[int, str | None]],
) -> dict[str, list[str]]:
    ids_by_domain = {}
    for event, (_, case_id) in zip(events, results, strict=True):
        response = client.get("/api/v1/events/sources", params={
            "source_domain": event.domain, "status": "accepted", "page_size": 100,
        })
        response.raise_for_status()
        ids_by_domain[event.domain] = sorted(
            source["id"] for source in response.json()["events"]
            if source["idempotency_key"] == event.payload["idempotency_key"]
            and source["is_synthetic"] is True and case_id is not None and source["case_id"] == case_id
        )
    return ids_by_domain


def replay_s14(client: httpx.Client, events: tuple[FixtureEvent, ...], *, queued: bool = False) -> dict[str, Any]:
    """Return compact assertions. Source response bodies stay out of the report."""
    preflight = client.get("/api/v1/replay/scenarios")
    if preflight.status_code != 200 or not isinstance(preflight.json(), list):
        return {"status": "failed", "reason": "synthetic_demo_preflight_failed", "events": []}

    results = [_post_event(client, event, queued=queued) for event in events]
    case_ids = {case_id for _, case_id in results if case_id is not None}
    before = _snapshot(client, case_ids)
    sources_before = _source_ids(client, events, results)
    replayed = [_post_event(client, event, queued=queued) for event in events]
    after = _snapshot(client, case_ids)
    sources_after = _source_ids(client, events, replayed)
    findings = {item["domain"] for case in before.values() for item in case["findings"]}
    actions = [action for case in before.values() for action in case["actions"]]
    approval_bound = {
        approval["action_id"] for case in before.values() for approval in case["approvals"]
        if approval["status"] == "Pending"
    }
    ehs_actions = [action for action in actions if action["domain"] == "ehs"]
    checks = {
        "every_event_attached": all(case_id is not None for _, case_id in results),
        "one_case": len(case_ids) == 1,
        "all_domain_findings": _DOMAINS.issubset(findings),
        "all_source_records_traceable": all(len(ids) == 1 for ids in sources_before.values()),
        "restricted_ehs_work_requires_approval": bool(ehs_actions) and all(
            action["requires_approval"] and action["id"] in approval_bound for action in ehs_actions
        ),
        "cases_remain_open": bool(before) and all(case["status"] != "Closed" for case in before.values()),
        "replay_preserves_cases_and_artifacts": (
            [case_id for _, case_id in results] == [case_id for _, case_id in replayed]
            and sources_before == sources_after and _signature(before) == _signature(after)
        ),
    }
    checks = {key: bool(value) for key, value in checks.items()}
    return {
        "status": "passed" if all(checks.values()) else "failed",
        "checks": checks,
        "source_event_ids": sources_before,
        "events": [
            {"domain": event.domain, "status_code": status, "case_id": case_id, "replay_status_code": repeat[0]}
            for event, (status, case_id), repeat in zip(events, results, replayed, strict=True)
        ],
    }
