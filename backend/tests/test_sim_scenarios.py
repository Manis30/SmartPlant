"""Executable evaluation tests for SmartPlant synthetic scenarios S01–S18 (offline & API end-to-end)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import RuleThreshold
from app.seed.seeder import reset_runtime_state, seed_plant_data
from sim.metrics import compute_suite_metrics
from sim.replay import evaluate_offline_scenario, replay_scenario_api
from sim.scenarios import scenarios_for_suite


@pytest.fixture()
def sim_client(worker_sessions):
    with worker_sessions() as db:
        seed_plant_data(db)
        for plant_id in ("PL-01", "PL-02", "PL-03"):
            reset_runtime_state(db, plant_id)
        rt = db.scalar(select(RuleThreshold).where(RuleThreshold.plant_id == "PL-01", RuleThreshold.key == "alarm_persistence"))
        if rt:
            rt.value_num = 3.0
        db.commit()
    with TestClient(app) as c:
        yield c


def test_offline_smoke_and_full_suites_execute_all_18_scenarios() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    smoke = scenarios_for_suite("smoke")
    assert [s.code for s in smoke] == ["S01", "S05", "S11", "S14", "S18"]

    full = scenarios_for_suite("full")
    assert len(full) == 18

    evaluated = []
    for scenario in full:
        res = evaluate_offline_scenario(scenario.code, seed=20261215, now_utc=now)
        assert res["evaluation_mode"] == "offline_deterministic"
        assert res["status"] == "passed", f"{scenario.code} failed: {res}"
        evaluated.append({"code": scenario.code, "evaluation_mode": res["evaluation_mode"], "execution_status": res["status"], "result": res})

    metrics = compute_suite_metrics(evaluated)
    assert metrics["executed_scenarios"] == 18
    assert metrics["passed_scenarios"] == 18
    assert metrics["failed_scenarios"] == 0
    assert metrics["detector_recall_measured"] == 1.0


@pytest.mark.parametrize("code", ["S01", "S05", "S11", "S14", "S15", "S16", "S17", "S18"])
def test_api_end_to_end_key_scenarios(sim_client: TestClient, code: str) -> None:
    start = datetime.now(timezone.utc) - timedelta(seconds=10)
    res = replay_scenario_api(
        sim_client,  # type: ignore[arg-type]
        code,
        seed=20261215,
        run_id=uuid4(),
        start=start,
        queued=False,
    )
    assert res["evaluation_mode"] == "api_end_to_end"
    assert res["status"] == "passed", f"{code} API evaluation failed: {res}"
