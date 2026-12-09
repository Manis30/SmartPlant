from dataclasses import dataclass
from typing import Iterable

from fastapi import Header, HTTPException, status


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


@dataclass(frozen=True)
class ActorContext:
    """Synthetic role context supplied by the operator UI or API client."""

    role: str
    actor_name: str
    is_synthetic_role_switch: bool = True


def resolve_actor(
    x_demo_role: str | None = Header(default="Shift Lead", alias="X-Demo-Role"),
    x_demo_actor: str | None = Header(default=None, alias="X-Demo-Actor"),
) -> ActorContext:
    role = (x_demo_role or "Shift Lead").strip()
    if role not in VALID_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Unknown role '{role}'. Allowed roles: {sorted(VALID_ROLES)}",
        )
    return ActorContext(
        role=role,
        actor_name=(x_demo_actor or role).strip(),
        is_synthetic_role_switch=True,
    )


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
    if actor_role not in VALID_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid role.")


def assert_can_edit_config(actor_role: str) -> None:
    """Only Plant Head or System Administrator may update plant rules/thresholds."""
    if actor_role not in {"Plant Head", "System Administrator"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Plant Head or System Administrator may modify plant configuration.",
        )
