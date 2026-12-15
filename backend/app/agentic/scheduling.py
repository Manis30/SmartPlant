"""Queue graph work from committed case lifecycle events."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import IncidentCase, RuleThreshold, ScheduledJob

GRAPH_JOB_TYPE = "case_graph"
GRAPH_TRIGGERS = frozenset({
    "case_opened", "case_updated", "approval_decided", "action_updated",
    "recovery_verified", "verification_updated", "verification_failed", "case_closed",
    "optimization_evaluated",
})


def graph_enabled(db: Session, plant_id: str) -> bool:
    return db.scalar(select(RuleThreshold.value_num).where(
        RuleThreshold.plant_id == plant_id, RuleThreshold.key == "agentic_runtime",
    ).order_by(RuleThreshold.updated_at_utc.desc(), RuleThreshold.id.desc()).limit(1)) == 1


def schedule_case_graph(
    db: Session, *, plant_id: str, case_id: str, outbox_id: int, trigger: str, now: datetime,
) -> None:
    if not graph_enabled(db, plant_id):
        return
    if not db.scalar(select(IncidentCase.id).where(
        IncidentCase.id == case_id, IncidentCase.plant_id == plant_id,
    )):
        return
    db.execute(insert(ScheduledJob).values(
        id=str(uuid.uuid4()), plant_id=plant_id, case_id=case_id, job_type=GRAPH_JOB_TYPE,
        dedupe_key=f"case-graph:outbox:{outbox_id}", status="queued", attempts=0,
        max_attempts=3, run_at_utc=now, created_at_utc=now,
        payload={"outbox_id": outbox_id, "trigger": trigger},
    ).on_conflict_do_nothing(index_elements=[ScheduledJob.plant_id, ScheduledJob.dedupe_key]))
