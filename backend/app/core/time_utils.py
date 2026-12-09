from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_plant_local_iso(dt: datetime | None, tz_name: str = "Asia/Kolkata") -> str | None:
    """Format a UTC datetime in configured plant-local timezone."""
    if dt is None:
        return None
    utc_dt = ensure_utc(dt)
    return utc_dt.astimezone(ZoneInfo(tz_name)).isoformat()
