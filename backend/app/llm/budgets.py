"""Durable daily reservation of estimated model usage before network I/O."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import SessionLocal, set_plant_scope

_RESERVE = text("""
    INSERT INTO llm_budget_windows
        (plant_id, is_synthetic, scope_key, window_day_utc, reserved_tokens)
    VALUES
        (:plant_id, :is_synthetic, :scope_key, timezone('UTC', now())::date, :tokens)
    ON CONFLICT (plant_id, is_synthetic, scope_key, window_day_utc)
    DO UPDATE SET reserved_tokens = llm_budget_windows.reserved_tokens + EXCLUDED.reserved_tokens
    WHERE llm_budget_windows.reserved_tokens + EXCLUDED.reserved_tokens <= :limit
    RETURNING reserved_tokens
""")


def estimate_reservation(
    *, purpose: str, system_prompt: str, context: dict[str, Any], max_tokens: int, max_retries: int,
) -> int:
    # Count UTF-8 bytes as input units, and allow for the provider message envelope.
    # This is a conservative operating estimate, not a provider billing measurement.
    fact_bytes = len(json.dumps(context, allow_nan=False).encode("utf-8"))
    instruction_bytes = len(purpose.encode("utf-8")) + len(system_prompt.encode("utf-8"))
    return (fact_bytes + instruction_bytes + 1024 + max_tokens) * (max_retries + 1)


def reserve_advisory_budget(
    *, plant_id: str, case_id: str | None, is_synthetic: bool, tokens: int,
) -> bool:
    """Commit both counters atomically or reserve neither. Plant is the current tenant boundary."""
    settings = get_settings()
    scopes = [("", settings.domo_plant_daily_token_budget)]
    if case_id:
        scopes.append((case_id, settings.domo_case_daily_token_budget))
    if tokens <= 0 or any(tokens > limit for _, limit in scopes):
        return False

    with SessionLocal() as db:
        set_plant_scope(db, plant_id)
        db.execute(text("SET LOCAL lock_timeout = '750ms'"))
        db.execute(text("SET LOCAL statement_timeout = '1500ms'"))
        for scope_key, limit in scopes:
            reserved = db.execute(_RESERVE, {
                "plant_id": plant_id, "is_synthetic": is_synthetic, "scope_key": scope_key,
                "tokens": tokens, "limit": limit,
            }).scalar_one_or_none()
            if reserved is None:
                db.rollback()
                return False
        db.commit()
        return True
