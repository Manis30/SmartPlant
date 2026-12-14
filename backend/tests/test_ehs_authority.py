from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1.domains import _assert_independent_clearer
from app.core.security import ActorContext, assert_can_execute
from app.core.time_utils import utcnow
from app.models import ApprovalRecord, EhsPanelHeartbeat, Notification, Plant, WorkAction, Zone
from app.services.followthrough import alert_on_panel_connectivity


def test_live_clearer_must_be_independent_of_all_recorded_participants():
    issuer = "https://identity.example.invalid"
    action = WorkAction(
        requested_by_issuer=issuer, requested_by_subject="reporter",
        started_by_issuer=issuer, started_by_subject="starter",
        completed_by_issuer=issuer, completed_by_subject="executor",
    )
    approval = ApprovalRecord(decided_by_issuer=issuer, decided_by_subject="approver")

    def actor(subject):
        return ActorContext("Plant Manager", "Same Display Name", auth_mode="oidc", issuer=issuer, subject=subject)

    for subject in ("reporter", "starter", "executor", "approver"):
        with pytest.raises(HTTPException) as denied:
            _assert_independent_clearer(actor(subject), action, approval)
        assert denied.value.status_code == 403
    _assert_independent_clearer(actor("independent"), action, approval)
    action.completed_by_subject = None
    with pytest.raises(HTTPException) as unknown:
        _assert_independent_clearer(actor("independent"), action, approval)
    assert unknown.value.status_code == 409


def test_execution_without_action_kind_is_denied():
    with pytest.raises(HTTPException) as denied:
        assert_can_execute("Production Line Supervisor")
    assert denied.value.status_code == 403


def test_panel_connectivity_alert_is_idempotent(worker_sessions):
    now = utcnow()
    with worker_sessions() as db:
        plant = Plant(
            id="PANEL-TEST", name="Example", short_name="Example", manufacturing_type="Assembly",
            timezone="Etc/UTC", currency_code="USD", currency_symbol="$", unit_system="metric",
            overtime_hourly_rate=27, is_synthetic=False,
        )
        db.add(plant)
        db.flush()
        db.add(Zone(id="PANEL-Z", plant_id=plant.id, name="Example zone", kind="Production", gx=0, gy=0))
        db.flush()
        panel = EhsPanelHeartbeat(
            id="test-panel", plant_id=plant.id, panel_id="P-1", zone_id="PANEL-Z", reported_state="connected",
            source_id="test", idempotency_key="test-1", source_ts_utc=now - timedelta(minutes=6),
            last_seen_at_utc=now - timedelta(minutes=6),
        )
        db.add(panel)
        db.flush()
        assert alert_on_panel_connectivity(db, plant_id=plant.id, now_utc=now) == 1
        db.flush()
        assert alert_on_panel_connectivity(db, plant_id=plant.id, now_utc=now) == 0
        notifications = db.scalars(select(Notification).where(Notification.plant_id == plant.id)).all()
        assert len(notifications) == 1
        assert "missed its heartbeat window" in notifications[0].body
