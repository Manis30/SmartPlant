from datetime import datetime, timezone
from uuid import UUID

import httpx
import pytest

from sim.replay import build_s14, replay_s14
from sim.run import _loopback_url

RUN = UUID("394c34c4-275e-4440-97fc-923875c92817")
CASE = "a81fe280-ed9c-4580-ac03-f75ccf24f684"
START = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_s14_fixture_is_reproducible_and_domain_keys_are_distinct():
    events = build_s14(seed=42, run_id=RUN, start=START)
    assert events == build_s14(seed=42, run_id=RUN, start=START)
    assert len({event.payload["idempotency_key"] for event in events}) == 4
    assert [event.payload["source_sequence"] for event in events] == [0, 1, 2, 3]


def test_replay_denied_by_demo_preflight_does_not_post_events():
    def reject(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/replay/scenarios"
        return httpx.Response(404)

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(reject)) as client:
        result = replay_s14(client, build_s14(seed=42, run_id=RUN, start=START))
    assert result["reason"] == "synthetic_demo_preflight_failed"
    assert result["events"] == []


@pytest.mark.parametrize("base_url", ["https://example.org", "http://127.0.0.1@site.test", "http://127.0.0.1/api"])
def test_replay_requires_loopback_origin(base_url):
    with pytest.raises(ValueError):
        _loopback_url(base_url)


@pytest.mark.parametrize("duplicate", [False, True])
def test_replay_evaluates_source_trace_and_detects_duplicate_actions(duplicate):
    events = build_s14(seed=42, run_id=RUN, start=START)
    post_count = 0

    def respond(request):
        nonlocal post_count
        if request.url.path.endswith("/replay/scenarios"):
            return httpx.Response(200, json=[])
        if request.method == "POST":
            post_count += 1
            return httpx.Response(200, json={"case_id": CASE})
        if request.url.path.endswith("/events/sources"):
            event = next(event for event in events if event.domain == request.url.params["source_domain"])
            # An unfiltered first page may already be full of unrelated newer events.
            if request.url.params.get("idempotency_key") != event.payload["idempotency_key"]:
                return httpx.Response(200, json={"events": [
                    {"idempotency_key": f"unrelated-{index}"} for index in range(100)
                ], "total": 101})
            return httpx.Response(200, json={"events": [{
                "id": event.domain, "idempotency_key": event.payload["idempotency_key"],
                "is_synthetic": True, "case_id": CASE,
            }]})
        actions = [{"id": "capa", "domain": "ehs", "requires_approval": True}]
        if duplicate and post_count == 8:
            actions.append({"id": "extra", "domain": "energy", "requires_approval": True})
        return httpx.Response(200, json={
            "id": CASE, "is_synthetic": True, "status": "Pending Approval",
            "actions": actions, "approvals": [{"id": "approval", "action_id": "capa", "status": "Pending"}],
            "findings": [{"id": event.domain, "domain": event.domain} for event in events],
            "recommendations": [], "evidence": [],
        })

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)) as client:
        result = replay_s14(client, events)
    assert result["checks"]["all_source_records_traceable"]
    assert result["checks"]["replay_preserves_cases_and_artifacts"] is not duplicate
    assert result["status"] == ("failed" if duplicate else "passed")
