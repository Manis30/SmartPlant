from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any, Iterable

from fastapi import Depends, Header, HTTPException, Query, Request, status
import httpx
import jwt
from jwt import PyJWK
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.system import IdentityPlantEntitlement

logger = logging.getLogger("smartplant.auth")

VALID_ROLES = {
    "Shift Lead",
    "Maintenance Lead",
    "Energy Manager",
    "Workforce Manager",
    "EHS Officer",
    "Department Manager",
    "Plant Head",
    "System Administrator",
}

ROLE_LEVELS = {
    "Shift Lead": 0,
    "Maintenance Lead": 0,
    "Energy Manager": 0,
    "Workforce Manager": 0,
    "EHS Officer": 0,
    "Department Manager": 1,
    "Plant Head": 2,
    "System Administrator": -1,  # Segregation of duties: config only, cannot approve/execute
}

DOMAIN_LEAD_ROLE = {
    "utilities": "Maintenance Lead",
    "energy": "Energy Manager",
    "workforce": "Workforce Manager",
    "ehs": "EHS Officer",
}

_FORBIDDEN_QUERY_TOKEN_KEYS = {"token", "access_token", "id_token", "jwt", "bearer"}
_SSE_COOKIE_ALLOWED_PATHS = {
    "/api/v1/live/stream",
    "/api/v1/live/events",
    "/api/v1/auth/me",
}


@dataclass(frozen=True)
class ActorContext:
    role: str
    actor_name: str
    plant_id: str = "PL-01"
    is_synthetic_role_switch: bool = True
    auth_mode: str = "demo"
    subject: str | None = None
    issuer: str | None = None
    allowed_plant_ids: tuple[str, ...] = ()
    token_exp_utc: datetime | None = None


class JWKSCache:
    """Thread-safe bounded JWKS fetcher and cache supporting key rotation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, float, list[dict[str, Any]]]] = {}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def get_keys(
        self,
        jwks_url: str,
        *,
        timeout_seconds: float,
        ttl_seconds: int,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(jwks_url)
            if entry is not None:
                expires_at, fetched_at, keys = entry
                if not force_refresh and now < expires_at:
                    return keys
                # Throttle forced kid-miss refreshes to avoid JWKS hammering
                if force_refresh and (now - fetched_at) < 5.0:
                    return keys

        try:
            with httpx.Client(timeout=timeout_seconds, follow_redirects=False) as client:
                resp = client.get(jwks_url, headers={"Accept": "application/json"})
                resp.raise_for_status()
                payload = resp.json()
        except httpx.HTTPError as exc:
            logger.warning("Failed to fetch OIDC JWKS endpoint (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication signing keys unavailable.",
            ) from exc
        except ValueError as exc:
            logger.warning("OIDC JWKS endpoint returned invalid JSON")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication signing keys invalid.",
            ) from exc

        raw_keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(raw_keys, list) or not raw_keys:
            logger.warning("OIDC JWKS payload contained no signing keys")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication signing keys empty.",
            )
        valid_keys = [k for k in raw_keys if isinstance(k, dict)]
        with self._lock:
            refreshed_at = time.monotonic()
            self._entries[jwks_url] = (refreshed_at + ttl_seconds, refreshed_at, valid_keys)
        return valid_keys


_jwks_cache = JWKSCache()


def _select_jwk(keys: list[dict[str, Any]], kid: str | None) -> dict[str, Any] | None:
    sig_keys = [k for k in keys if k.get("use") in (None, "sig")]
    if kid:
        for k in sig_keys:
            if k.get("kid") == kid:
                return k
        return None
    if len(sig_keys) == 1:
        return sig_keys[0]
    return None


def verify_oidc_jwt(token: str, settings: Settings) -> dict[str, Any]:
    """Validate an OIDC bearer JWT against configured algorithms, JWKS, issuer, and audience."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        logger.warning("Rejected malformed JWT header (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    alg = str(header.get("alg") or "").strip()
    allowed_algs = settings.oidc_algorithms_list
    if not alg or alg.lower() == "none" or alg not in allowed_algs:
        logger.warning("Rejected JWT with disallowed alg=%s", alg or "missing")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unsupported or disallowed token signing algorithm.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    kid = header.get("kid")
    keys = _jwks_cache.get_keys(
        settings.oidc_jwks_url.strip(),
        timeout_seconds=settings.oidc_jwks_timeout_seconds,
        ttl_seconds=settings.oidc_jwks_cache_ttl_seconds,
        force_refresh=False,
    )
    matched = _select_jwk(keys, kid)
    if matched is None and kid:
        keys = _jwks_cache.get_keys(
            settings.oidc_jwks_url.strip(),
            timeout_seconds=settings.oidc_jwks_timeout_seconds,
            ttl_seconds=settings.oidc_jwks_cache_ttl_seconds,
            force_refresh=True,
        )
        matched = _select_jwk(keys, kid)

    if matched is None:
        logger.warning("Rejected JWT: signing key kid=%s not found in JWKS", kid or "none")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown token signing key.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        signing_key = PyJWK.from_dict(matched).key
    except Exception as exc:
        logger.warning("Rejected JWT: invalid JWK material (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid signing key configuration.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    try:
        claims = jwt.decode(
            token,
            key=signing_key,
            algorithms=allowed_algs,
            audience=settings.oidc_audience.strip(),
            issuer=settings.oidc_issuer.strip(),
            leeway=settings.oidc_clock_skew_seconds,
            options={
                "require": ["exp", "iss", "aud", settings.oidc_subject_claim],
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_iss": True,
                "verify_aud": True,
            },
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.ImmatureSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is not yet valid (nbf).",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.InvalidIssuerError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token issuer mismatch.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.InvalidAudienceError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token audience mismatch.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.MissingRequiredClaimError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is missing a required security claim.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.PyJWTError as exc:
        logger.warning("Rejected JWT validation (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    return claims


def _extract_string_list_claim(claims: dict[str, Any], claim_name: str) -> tuple[bool, list[str]]:
    if claim_name not in claims or claims[claim_name] is None:
        return False, []
    val = claims[claim_name]
    if isinstance(val, str):
        items = [part.strip() for part in val.replace(",", " ").split() if part.strip()]
        return True, items
    if isinstance(val, list):
        items = []
        for entry in val:
            if not isinstance(entry, str) or not entry.strip():
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Malformed claim entry in '{claim_name}'.",
                )
            items.append(entry.strip())
        return True, items
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Malformed claim type for '{claim_name}'.",
    )


def _extract_role_claims(claims: dict[str, Any], settings: Settings) -> list[str]:
    raw_roles: list[str] = []
    single_claim = claims.get(settings.oidc_role_claim)
    if single_claim is not None:
        if not isinstance(single_claim, str) or not single_claim.strip():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Malformed '{settings.oidc_role_claim}' claim.",
            )
        raw_roles.append(single_claim.strip())

    has_multi, multi_roles = _extract_string_list_claim(claims, settings.oidc_roles_claim)
    if has_multi:
        raw_roles.extend(multi_roles)
    return raw_roles


def _map_token_roles(raw_roles: list[str], settings: Settings) -> list[str]:
    mapping = settings.oidc_role_mapping
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_roles:
        if raw in mapping:
            mapped = mapping[raw]
        elif raw in VALID_ROLES:
            mapped = raw
        elif settings.oidc_allow_unmapped_groups:
            continue
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Unknown or unmapped identity role '{raw}'.",
            )
        if mapped not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Mapped role '{mapped}' is not a valid SmartPlant role.",
            )
        if mapped not in seen:
            seen.add(mapped)
            resolved.append(mapped)
    return resolved


def extract_bearer_token_from_header(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header must use Bearer token format.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return parts[1].strip()


def _resolve_requested_plant_selector(
    plant_id: str | None,
    x_plant_id: str | None,
) -> str | None:
    q_pid = plant_id.strip() if plant_id is not None and plant_id.strip() else None
    h_pid = x_plant_id.strip() if x_plant_id is not None and x_plant_id.strip() else None
    if q_pid and len(q_pid) > 32:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid plant_id.")
    if h_pid and len(h_pid) > 32:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid X-Plant-Id.")
    if q_pid and h_pid and q_pid != h_pid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Header X-Plant-Id conflicts with requested plant_id.",
        )
    return q_pid or h_pid


def _check_no_query_token(request: Request) -> None:
    for key in request.query_params.keys():
        if key.lower() in _FORBIDDEN_QUERY_TOKEN_KEYS:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Bearer tokens must not be passed in URL query strings.",
                headers={"WWW-Authenticate": "Bearer"},
            )


def _extract_oidc_request_token(
    request: Request,
    authorization: str | None,
    settings: Settings,
) -> str:
    _check_no_query_token(request)
    token = extract_bearer_token_from_header(authorization)
    if token:
        return token

    cookie_name = settings.oidc_sse_cookie_name.strip()
    if (
        cookie_name
        and request.method.upper() == "GET"
        and request.url.path in _SSE_COOKIE_ALLOWED_PATHS
    ):
        cookie_val = request.cookies.get(cookie_name)
        if cookie_val and cookie_val.strip():
            return cookie_val.strip()

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing bearer authentication credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def resolve_oidc_actor_from_claims(
    claims: dict[str, Any],
    *,
    db: Session,
    settings: Settings,
    requested_plant_id: str | None,
) -> ActorContext:
    subject = str(claims.get(settings.oidc_subject_claim) or "").strip()
    if not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is missing a non-empty subject claim.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    issuer = str(claims.get("iss") or settings.oidc_issuer).strip()

    db_rows = db.scalars(
        select(IdentityPlantEntitlement).where(
            IdentityPlantEntitlement.issuer == issuer,
            IdentityPlantEntitlement.subject == subject,
            IdentityPlantEntitlement.is_active.is_(True),
        )
    ).all()
    db_plant_roles: dict[str, str | None] = {row.plant_id: row.role for row in db_rows}
    db_display_name = next((r.display_name for r in db_rows if r.display_name), None)

    has_plants_claim, token_plants = _extract_string_list_claim(claims, settings.oidc_plants_claim)
    for pid in token_plants:
        if len(pid) > 32:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token contains invalid plant_id entitlement.",
            )

    if has_plants_claim and db_rows:
        allowed_plants = sorted(set(token_plants) & set(db_plant_roles.keys()))
    elif has_plants_claim:
        allowed_plants = sorted(set(token_plants))
    elif db_rows:
        allowed_plants = sorted(db_plant_roles.keys())
    else:
        allowed_plants = []

    if not allowed_plants:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated identity has no active SmartPlant plant entitlements.",
        )

    if requested_plant_id is not None:
        if requested_plant_id not in allowed_plants:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Identity is not entitled to access plant '{requested_plant_id}'.",
            )
        target_plant_id = requested_plant_id
    elif len(allowed_plants) == 1:
        target_plant_id = allowed_plants[0]
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Multiple plant entitlements exist for this identity; specify plant_id explicitly.",
        )

    raw_roles = _extract_role_claims(claims, settings)
    token_valid_roles = _map_token_roles(raw_roles, settings)
    db_role = db_plant_roles.get(target_plant_id)

    if db_role is not None:
        if db_role not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Stored plant entitlement role '{db_role}' is invalid.",
            )
        if token_valid_roles and db_role not in token_valid_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token role claims do not authorize the assigned server-side plant role.",
            )
        resolved_role = db_role
    else:
        if not token_valid_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authenticated identity lacks a recognized SmartPlant role claim.",
            )
        if len(token_valid_roles) > 1:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Ambiguous multi-role claims; configure a single SmartPlant role or per-plant entitlement.",
            )
        resolved_role = token_valid_roles[0]

    actor_name = (
        str(
            claims.get(settings.oidc_name_claim)
            or claims.get("preferred_username")
            or db_display_name
            or subject
        ).strip()
    )[:120]

    exp_raw = claims.get("exp")
    exp_dt = (
        datetime.fromtimestamp(int(exp_raw), tz=timezone.utc)
        if isinstance(exp_raw, (int, float))
        else None
    )

    return ActorContext(
        role=resolved_role,
        actor_name=actor_name or subject[:120],
        plant_id=target_plant_id,
        is_synthetic_role_switch=False,
        auth_mode="oidc",
        subject=subject,
        issuer=issuer,
        allowed_plant_ids=tuple(allowed_plants),
        token_exp_utc=exp_dt,
    )


def resolve_actor(
    request: Request,
    plant_id: str | None = Query(default=None),
    x_plant_id: str | None = Header(default=None, alias="X-Plant-Id"),
    x_demo_role: str | None = Header(default=None, alias="X-Demo-Role"),
    x_demo_actor: str | None = Header(default=None, alias="X-Demo-Actor"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> ActorContext:
    settings = get_settings()
    _check_no_query_token(request)
    requested_pid = _resolve_requested_plant_selector(plant_id, x_plant_id)

    if settings.demo_auth_enabled:
        role = (x_demo_role or "Shift Lead").strip()
        if role not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Unknown role '{role}'. Allowed roles: {sorted(VALID_ROLES)}",
            )
        resolved_plant = requested_pid or "PL-01"
        return ActorContext(
            role=role,
            actor_name=(x_demo_actor or role).strip()[:120],
            plant_id=resolved_plant,
            is_synthetic_role_switch=True,
            auth_mode="demo",
            allowed_plant_ids=(resolved_plant,),
        )

    # Production / OIDC mode: demo headers are ignored/rejected, never trusted.
    token = _extract_oidc_request_token(request, authorization, settings)
    claims = verify_oidc_jwt(token, settings)
    return resolve_oidc_actor_from_claims(
        claims,
        db=db,
        settings=settings,
        requested_plant_id=requested_pid,
    )


def resolve_plant_id(actor: ActorContext = Depends(resolve_actor)) -> str:
    return actor.plant_id


def assert_can_approve(
    actor_role: str,
    case_level: int,
    required_roles: Iterable[str],
    domains_involved: Iterable[str],
) -> None:
    """Enforce approval authority & segregation of duties."""
    if actor_role == "System Administrator":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System Administrator cannot approve operational actions (segregation of duties).",
        )
    req_set = set(required_roles)
    if actor_role == "Plant Head":
        return
    if actor_role == "Department Manager" and case_level <= 1:
        return
    if actor_role in req_set:
        return
    # Allow Shift Lead at Level 0
    if actor_role == "Shift Lead" and case_level == 0:
        return
    # Domain leads can decide Level 0 when their domain is involved
    domain_role_map = {v: k for k, v in DOMAIN_LEAD_ROLE.items()}
    if case_level == 0 and actor_role in domain_role_map:
        if domain_role_map[actor_role] in set(domains_involved):
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Role '{actor_role}' is not authorized to decide level-{case_level} approvals (requires {sorted(req_set)}).",
    )


def assert_can_execute(actor_role: str, action_domain: str | None = None) -> None:
    """Enforce execution authority (System Admin & Department Manager cannot execute field repairs)."""
    if actor_role == "System Administrator":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System Administrator cannot execute operational work actions (segregation of duties).",
        )
    if actor_role == "Department Manager":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Department Manager reviews/approves escalations and does not directly execute field actions.",
        )
    if actor_role not in VALID_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid role.")


def assert_can_edit_config(actor_role: str) -> None:
    """Only Plant Head or System Administrator may update plant rules/thresholds."""
    if actor_role not in {"Plant Head", "System Administrator"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Plant Head or System Administrator may modify plant configuration.",
        )
