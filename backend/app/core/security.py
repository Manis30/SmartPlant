from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import logging
import secrets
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
from app.core.time_utils import utcnow
from app.db.session import get_db, set_oidc_identity_scope, set_plant_scope, set_service_account_scope
from app.models.plant import Plant
from app.models.system import AppRolePermission, IdentityPlantEntitlement, IntegrationServiceAccount

logger = logging.getLogger("smartplant.auth")

VALID_ROLES = {
    "Workforce Coordinator",
    "Production Line Supervisor",
    "Plant Manager",
}

ROLE_LEVELS = {
    "Workforce Coordinator": 0,
    "Production Line Supervisor": 1,
    "Plant Manager": 2,
}

DOMAIN_LEAD_ROLE = {
    "utilities": "Production Line Supervisor",
    "energy": "Production Line Supervisor",
    "production": "Production Line Supervisor",
    "workforce": "Workforce Coordinator",
    "ehs": "Production Line Supervisor",
}

LEGACY_ROLE_ALIASES = {
    "Shift Lead": "Production Line Supervisor",
    "Maintenance Lead": "Production Line Supervisor",
    "Energy Manager": "Production Line Supervisor",
    "EHS Officer": "Production Line Supervisor",
    "Workforce Manager": "Workforce Coordinator",
    "Department Manager": "Production Line Supervisor",
    "Plant Head": "Plant Manager",
    "Plant Admin / Technical Manager": "Plant Manager",
    "Plant Admin": "Plant Manager",
    "Technical Manager": "Plant Manager",
    "HR / Workforce Coordinator": "Workforce Coordinator",
    "Plant / Line Supervisor": "Production Line Supervisor",
}


def canonical_role(role: str | None) -> str | None:
    if role in VALID_ROLES:
        return role
    return LEGACY_ROLE_ALIASES.get(role or "")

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
    employee_id: str | None = None
    allowed_plant_ids: tuple[str, ...] = ()
    token_exp_utc: datetime | None = None
    service_scope: str | None = None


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
            mapped = canonical_role(mapping[raw])
        elif canonical_role(raw):
            mapped = canonical_role(raw)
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

    set_oidc_identity_scope(db, issuer, subject)
    db_rows = db.scalars(
        select(IdentityPlantEntitlement).where(
            IdentityPlantEntitlement.issuer == issuer,
            IdentityPlantEntitlement.subject == subject,
            IdentityPlantEntitlement.is_active.is_(True),
        )
    ).all()
    db_plant_roles: dict[str, str | None] = {row.plant_id: row.role for row in db_rows}
    db_employee_ids: dict[str, str | None] = {row.plant_id: row.employee_id for row in db_rows}
    db_display_name = next((r.display_name for r in db_rows if r.display_name), None)

    has_plants_claim, token_plants = _extract_string_list_claim(claims, settings.oidc_plants_claim)
    for pid in token_plants:
        if len(pid) > 32:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token contains invalid plant_id entitlement.",
            )

    if not db_rows:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="An active server-side plant entitlement is required.",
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

    # The server-side entitlement above authorizes the target before any
    # plant-owned employee row is read under PostgreSQL RLS.
    set_plant_scope(db, target_plant_id)
    employee_id = db_employee_ids.get(target_plant_id)
    if employee_id:
        from app.models.workforce_ehs import Employee

        employee = db.get(Employee, employee_id)
        if not employee or employee.plant_id != target_plant_id or not employee.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Identity employee mapping is inactive or does not belong to the entitled plant.",
            )

    raw_roles = _extract_role_claims(claims, settings)
    token_valid_roles = _map_token_roles(raw_roles, settings)
    stored_db_role = db_plant_roles.get(target_plant_id)
    db_role = canonical_role(stored_db_role)

    if db_role is not None:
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
        employee_id=employee_id,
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
        role = (x_demo_role or "Production Line Supervisor").strip()
        if role not in VALID_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Unknown role '{role}'. Allowed roles: {sorted(VALID_ROLES)}",
            )
        resolved_plant = requested_pid or "PL-01"
        set_plant_scope(db, resolved_plant)
        selected_plant = db.get(Plant, resolved_plant)
        if not selected_plant:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Plant '{resolved_plant}' was not found.")
        if not selected_plant.is_synthetic:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo authentication is restricted to synthetic development plants.",
            )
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
    actor = resolve_oidc_actor_from_claims(
        claims,
        db=db,
        settings=settings,
        requested_plant_id=requested_pid,
    )
    set_plant_scope(db, actor.plant_id)
    return actor


_SERVICE_SCOPE_ROLE = {
    "production": "Production Line Supervisor",
    "utilities": "Production Line Supervisor",
    "workforce": "Workforce Coordinator",
    "ehs": "Production Line Supervisor",
}


def resolve_ingestion_actor(
    request: Request,
    plant_id: str | None = Query(default=None),
    x_plant_id: str | None = Header(default=None, alias="X-Plant-Id"),
    x_demo_role: str | None = Header(default=None, alias="X-Demo-Role"),
    x_demo_actor: str | None = Header(default=None, alias="X-Demo-Actor"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    service_token: str | None = Header(default=None, alias="X-SmartPlant-Service-Token"),
    db: Session = Depends(get_db),
) -> ActorContext:
    """Authenticate a narrowly-scoped ingestion principal or fall back to normal OIDC/demo."""
    if not service_token:
        return resolve_actor(
            request,
            plant_id=plant_id,
            x_plant_id=x_plant_id,
            x_demo_role=x_demo_role,
            x_demo_actor=x_demo_actor,
            authorization=authorization,
            db=db,
        )

    _check_no_query_token(request)
    if authorization or x_demo_role or x_demo_actor:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Use one authentication method per request.")
    try:
        prefix, secret = service_token.split(".", 1)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid service credential.") from exc
    candidate_hash = hashlib.sha256(service_token.encode("utf-8")).hexdigest()
    set_service_account_scope(db, prefix, candidate_hash)
    account = db.scalar(
        select(IntegrationServiceAccount).where(
            IntegrationServiceAccount.token_prefix == prefix,
            IntegrationServiceAccount.is_active.is_(True),
        )
    )
    now_utc = utcnow()
    if not account or not hmac.compare_digest(account.token_hash, candidate_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid service credential.",
            headers={"WWW-Authenticate": "SmartPlant-Service"},
        )
    if account.expires_at_utc <= now_utc:
        account.is_active = False
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Service credential has expired.")
    account.last_used_at_utc = now_utc
    requested_plant = _resolve_requested_plant_selector(plant_id, x_plant_id)
    if requested_plant and requested_plant != account.plant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Service credential is bound to another plant.")
    set_plant_scope(db, account.plant_id)
    plant = db.get(Plant, account.plant_id)
    if not plant or plant.is_synthetic:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Service credentials are restricted to live plants.")
    role = _SERVICE_SCOPE_ROLE.get(account.source_domain)
    if not role:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Service credential has an unsupported scope.")
    return ActorContext(
        role=role,
        actor_name=f"service:{account.name}"[:120],
        plant_id=account.plant_id,
        is_synthetic_role_switch=False,
        auth_mode="service_account",
        issuer="urn:smartplant:service-account",
        subject=account.id,
        allowed_plant_ids=(account.plant_id,),
        service_scope=account.source_domain,
    )


def resolve_ingestion_plant_id(actor: ActorContext = Depends(resolve_ingestion_actor)) -> str:
    return actor.plant_id


def require_ingestion_scope(actor: ActorContext, scope: str) -> None:
    if actor.auth_mode == "service_account" and actor.service_scope != scope:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Service credential is not scoped for {scope} intake.")


def resolve_plant_id(actor: ActorContext = Depends(resolve_actor)) -> str:
    return actor.plant_id


def assert_can_approve(
    actor_role: str,
    case_level: int,
    required_roles: Iterable[str],
    domains_involved: Iterable[str],
    *,
    db: Session | None = None,
    plant_id: str | None = None,
) -> None:
    """Enforce approval authority & segregation of duties."""
    actor_role = canonical_role(actor_role) or actor_role
    req_set = {canonical_role(role) or role for role in required_roles}
    permission = _get_role_permission(db, plant_id, actor_role)
    if db is not None and plant_id and permission is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{actor_role}' has no approval permission configured for this plant.",
        )
    if permission is not None and (
        not permission.can_approve or permission.approval_level < case_level
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{actor_role}' is not authorized to approve level-{case_level} work at this plant.",
        )
    if actor_role == "Plant Manager":
        return
    if actor_role in req_set:
        return
    if actor_role == "Production Line Supervisor" and case_level <= 1:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"Role '{actor_role}' is not authorized to decide level-{case_level} approvals (requires {sorted(req_set)}).",
    )


def assert_can_execute(
    actor_role: str,
    action_domain: str | None = None,
    *,
    db: Session | None = None,
    plant_id: str | None = None,
    action_kind: str | None = None,
) -> None:
    """Enforce plant capability plus the canonical persona's separation of duties."""
    if not action_kind or db is None or not plant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Plant and action policy are required.")
    actor_role = canonical_role(actor_role) or actor_role
    if actor_role not in VALID_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid role.")
    permission = _get_role_permission(db, plant_id, actor_role)
    if permission is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{actor_role}' has no execution permission configured for this plant.",
        )
    if not permission.can_execute_actions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{actor_role}' is not authorized to execute operational actions at this plant.",
        )
    from app.services.config_service import get_action_policy

    policy = get_action_policy(db, plant_id, action_kind)
    allowed_roles = {canonical_role(role) or role for role in (policy.executor_roles or [])} if policy else set()
    if actor_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"No current executor policy authorizes role '{actor_role}' for action '{action_kind}'.",
        )


def assert_can_edit_config(
    actor_role: str,
    *,
    db: Session | None = None,
    plant_id: str | None = None,
) -> None:
    """Only the Plant Manager may update plant rules and thresholds."""
    actor_role = canonical_role(actor_role) or actor_role
    permission = _get_role_permission(db, plant_id, actor_role)
    can_edit = permission.can_edit_config if permission is not None else actor_role == "Plant Manager"
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This role is not authorized to modify plant configuration.",
        )


def _get_role_permission(db: Session | None, plant_id: str | None, actor_role: str) -> AppRolePermission | None:
    if db is None or not plant_id:
        return None
    return db.scalar(
        select(AppRolePermission).where(
            AppRolePermission.plant_id == plant_id,
            AppRolePermission.role == actor_role,
        )
    )
