"""Provision a live plant and its first manager using the migration login."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.session import SessionLocal, set_plant_scope
from app.models import AppRolePermission, IdentityPlantEntitlement, Plant, RuleThreshold
from app.schemas.api import PriorityWeightsRequest
from app.services.config_service import CONFIG_KEYS, valid_numeric_config
from app.services.recovery_coordinator import _acquire_xact_lock, log_audit


class Principal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    issuer: str = Field(min_length=1, max_length=255)
    subject: str = Field(min_length=1, max_length=255)


class RolePermissionProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["Plant Manager", "Production Line Supervisor", "Workforce Coordinator"]
    approval_level: int = Field(ge=0, le=2)
    can_approve: bool
    can_execute_actions: bool


class LivePlantProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    name: str = Field(min_length=1, max_length=200)
    short_name: str = Field(min_length=1, max_length=64)
    manufacturing_type: str = Field(min_length=1, max_length=120)
    timezone: str = Field(min_length=1, max_length=64)
    currency_code: str = Field(pattern=r"^[A-Z]{3}$")
    currency_symbol: str = Field(min_length=1, max_length=8)
    unit_system: str = Field(min_length=1, max_length=16)
    overtime_hourly_rate: float = Field(ge=0, allow_inf_nan=False)
    priority_weights: PriorityWeightsRequest
    manager: Principal
    operator: Principal
    thresholds: dict[str, float]
    role_permissions: list[RolePermissionProfile] = Field(min_length=1, max_length=3)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Use a valid IANA timezone") from exc
        return value

    @field_validator("thresholds")
    @classmethod
    def validate_thresholds(cls, values: dict[str, float]) -> dict[str, float]:
        for key, value in values.items():
            if key not in CONFIG_KEYS or not valid_numeric_config(key, value):
                raise ValueError(f"Unknown or invalid numeric configuration '{key}'")
        return values

    @field_validator("role_permissions")
    @classmethod
    def validate_role_permissions(cls, values: list[RolePermissionProfile]) -> list[RolePermissionProfile]:
        roles = {value.role for value in values}
        if "Plant Manager" not in roles or len(values) != len(roles):
            raise ValueError("Provide one Plant Manager permission row and at most one row per other role.")
        return values

    @field_validator("priority_weights")
    @classmethod
    def validate_priority_weights(cls, values: PriorityWeightsRequest) -> PriorityWeightsRequest:
        if sum(values.model_dump().values()) <= 0:
            raise ValueError("At least one priority weight must be positive.")
        return values


def provision_live_plant(db: Session, profile: LivePlantProfile) -> None:
    if db.scalar(text("SELECT current_user")) != "smartplant_migrator":
        raise ValueError("Live plant provisioning requires the smartplant_migrator database login.")
    set_plant_scope(db, profile.id)
    _acquire_xact_lock(db, "plant_provisioning", profile.id)
    if db.get(Plant, profile.id):
        raise ValueError(f"Plant '{profile.id}' already exists.")
    db.add(Plant(
        **profile.model_dump(exclude={"manager", "operator", "thresholds", "role_permissions"}),
        is_synthetic=False,
    ))
    db.flush()
    db.add(IdentityPlantEntitlement(
        plant_id=profile.id, role="Plant Manager", **profile.manager.model_dump(),
    ))
    groups = {"Plant Manager": "Manager", "Production Line Supervisor": "Supervisor",
              "Workforce Coordinator": "Workforce"}
    for permission in profile.role_permissions:
        db.add(AppRolePermission(
            plant_id=profile.id, ui_group=groups[permission.role],
            can_edit_config=permission.role == "Plant Manager", **permission.model_dump(),
        ))
    for key, value in profile.thresholds.items():
        db.add(RuleThreshold(plant_id=profile.id, key=key, category="rule",
                             value_num=value, updated_by="Plant Provisioning"))
    log_audit(
        db, plant_id=profile.id, actor_role="Plant Provisioning", actor_name="Migration operator",
        actor_issuer=profile.operator.issuer, actor_subject=profile.operator.subject,
        kind="live_plant_provisioned", message="Provisioned plant configuration and first manager.",
        details={"manager": profile.manager.model_dump(), "configuration_keys": sorted(profile.thresholds)},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    if not get_settings().migration_mode:
        parser.error("Set MIGRATION_MODE=true for this command.")
    profile = LivePlantProfile.model_validate_json(args.profile.read_text(encoding="utf-8"))
    with SessionLocal.begin() as db:
        provision_live_plant(db, profile)
    print(f"Provisioned live plant {profile.id}")


if __name__ == "__main__":
    main()
