"""Attribute MES observation series to a case without mutating case activity."""
from __future__ import annotations

from datetime import datetime, timedelta
from collections import defaultdict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import IncidentCase, LineStateTransition
from app.services.config_service import get_num_config, get_threshold_map


def attribute_line_observations(
    db: Session, *, case: IncidentCase, now_utc: datetime | None = None,
) -> dict[str, list[LineStateTransition]]:
    """Return plant/line/time/provenance-scoped observations for impact and verification.

    This deliberately does not set ``SourceEvent.case_id`` or update case activity.
    MES samples arriving during a verification hold must not supersede that hold.
    """
    if not case.affected_lines:
        return {}
    tmap = get_threshold_map(db, case.plant_id)
    lead_s = get_num_config(tmap, "downtime_attribution_lead_s", 900.0)
    start = ensure_utc(case.opened_at_utc) - timedelta(seconds=lead_s)
    end = ensure_utc(case.closed_at_utc) if case.closed_at_utc else ensure_utc(now_utc or utcnow())
    rows = db.scalars(
        select(LineStateTransition).where(
            LineStateTransition.plant_id == case.plant_id,
            LineStateTransition.line_id.in_(list(case.affected_lines or [])),
            LineStateTransition.is_synthetic.is_(bool(case.is_synthetic)),
            LineStateTransition.quality_status == "good",
            LineStateTransition.observed_at_utc >= start,
            LineStateTransition.observed_at_utc <= end,
        ).order_by(LineStateTransition.observed_at_utc, LineStateTransition.id)
    ).all()
    grouped: dict[str, list[LineStateTransition]] = defaultdict(list)
    for row in rows:
        grouped[row.line_id].append(row)
    return dict(grouped)
