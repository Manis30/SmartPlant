from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, Response

from app.core.config import get_settings
from app.core.security import (
    ActorContext,
    extract_bearer_token_from_header,
    resolve_actor,
)

router = APIRouter()


@router.get("/auth/me")
def get_current_identity(
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Return the authenticated (or explicitly enabled demo) actor identity, role, and plant entitlements."""
    settings = get_settings()
    return {
        "auth_mode": actor.auth_mode,
        "demo_auth_enabled": settings.demo_auth_enabled,
        "is_synthetic_role_switch": actor.is_synthetic_role_switch,
        "actor_name": actor.actor_name,
        "role": actor.role,
        "plant_id": actor.plant_id,
        "allowed_plant_ids": list(actor.allowed_plant_ids),
        "subject": actor.subject,
        "issuer": actor.issuer,
        "token_exp_utc": actor.token_exp_utc.isoformat() if actor.token_exp_utc else None,
        "advisory_only": True,
    }


@router.post("/auth/sse-session")
def create_sse_cookie_session(
    response: Response,
    authorization: str | None = Header(default=None, alias="Authorization"),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """
    Exchange a verified Authorization: Bearer JWT for an HttpOnly cookie scoped to GET SSE/stream routes.
    Avoids placing bearer JWTs into EventSource URL query strings.
    Alternatively, clients may stream /api/v1/live/stream directly via authenticated fetch() with Authorization: Bearer.
    """
    settings = get_settings()
    if settings.demo_auth_enabled:
        return {
            "status": "demo_mode",
            "auth_mode": "demo",
            "cookie_set": False,
            "plant_id": actor.plant_id,
            "role": actor.role,
            "advisory_only": True,
        }

    token = extract_bearer_token_from_header(authorization)
    if not token:
        # POST cookie exchange never reads existing cookies; defensive check
        return {"status": "unauthorized", "cookie_set": False}

    max_age: int | None = None
    if actor.token_exp_utc is not None:
        remaining = int((actor.token_exp_utc - datetime.now(timezone.utc)).total_seconds())
        max_age = max(1, remaining)

    response.set_cookie(
        key=settings.oidc_sse_cookie_name,
        value=token,
        httponly=True,
        secure=settings.sse_cookie_secure_effective,
        samesite=settings.oidc_sse_cookie_samesite,
        path="/api/v1",
        max_age=max_age,
    )
    return {
        "status": "cookie_set",
        "auth_mode": "oidc",
        "cookie_set": True,
        "cookie_name": settings.oidc_sse_cookie_name,
        "samesite": settings.oidc_sse_cookie_samesite,
        "secure": settings.sse_cookie_secure_effective,
        "plant_id": actor.plant_id,
        "role": actor.role,
        "expires_at_utc": actor.token_exp_utc.isoformat() if actor.token_exp_utc else None,
        "advisory_only": True,
    }


@router.post("/auth/logout")
def clear_sse_cookie_session(response: Response) -> dict[str, Any]:
    """Clear the HttpOnly SSE session cookie."""
    settings = get_settings()
    response.delete_cookie(
        key=settings.oidc_sse_cookie_name,
        path="/api/v1",
        httponly=True,
        secure=settings.sse_cookie_secure_effective,
        samesite=settings.oidc_sse_cookie_samesite,
    )
    return {
        "status": "signed_out",
        "cookie_cleared": True,
        "advisory_only": True,
    }
