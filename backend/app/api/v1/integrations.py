from __future__ import annotations

import csv
import hashlib
import io
import json
import uuid
import os
import secrets
from datetime import date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.api.v1.domains import _reject_live_feed_to_synthetic_plant
from app.core.config import get_settings
from app.core.security import (
    ActorContext,
    assert_can_edit_config,
    require_ingestion_scope,
    resolve_actor,
    resolve_ingestion_actor,
    resolve_ingestion_plant_id,
    resolve_plant_id,
)
from app.core.time_utils import ensure_utc, to_plant_local_iso, utcnow
from app.db.session import get_db
from app.models import (
    AssetDependency,
    ApprovalRecord,
    Certification,
    CmmsWorkRequestDraft,
    Employee,
    EmployeeSkill,
    SkillDefinition,
    AssetSkillRequirement,
    IncidentCase,
    IntegrationServiceAccount,
    PlantCmmsRoute,
    PayrollSettlement,
    PermitToWorkStatus,
    PlantKnowledgeDocument,
    EnergyBaselineMv,
    EnergyMvWindowEvidence,
    PlantConnector,
    PlantNotificationRoute,
    MeterBoundary,
    ProductionLine,
    ProductionOrder,
    Shift,
    LineBaselineSec,
    TariffSchedule,
    TagMapping,
    UtilityAsset,
    Vendor,
    Zone,
    WorkAction,
)
from app.schemas.api import (
    CmmsRouteUpdateRequest,
    OpcUaConnectorUpdateRequest,
    TeamsNotificationRouteUpdateRequest,
    WorkforceChangeEventRequest,
)
from app.services.agents.workforce_agent import canonical_skill_code
from app.services.config_service import get_plant
from app.services.event_ingest_queue import enqueue_event_job
from app.services.event_bus import live_bus
from app.services.recovery_coordinator import log_audit

router = APIRouter()


class _MasterRow(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _ZoneMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=160)
    kind: str = Field(min_length=1, max_length=48)
    gx: int = 0
    gy: int = 0
    line_id: str | None = Field(default=None, max_length=32)


class _ShiftMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=16)
    name: str = Field(min_length=1, max_length=48)
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=0, le=23)
    label: str = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _valid_shift_window(self) -> "_ShiftMaster":
        if self.start_hour == self.end_hour:
            raise ValueError("start_hour and end_hour must differ; overnight shifts may cross midnight.")
        return self


class _LineMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=32)
    short_code: str = Field(min_length=1, max_length=16)
    name: str = Field(min_length=1, max_length=160)
    zone_id: str = Field(min_length=1, max_length=32)
    required_crew: int = Field(ge=0, le=1000)
    rated_uph: float = Field(gt=0, le=1_000_000)
    base_kw: float = Field(ge=0, le=10_000_000)
    standby_frac: float = Field(ge=0, le=1)
    uses_compressed_air: bool
    unit_name: str = Field(min_length=1, max_length=64)


class _AssetMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=160)
    zone_id: str = Field(min_length=1, max_length=32)
    asset_type: str = Field(min_length=1, max_length=48)
    rated_kw: float = Field(default=0, ge=0, le=10_000_000)
    owner_role: str = Field(default="Production Line Supervisor", max_length=64)


class _DependencyMaster(_MasterRow):
    upstream_asset_id: str = Field(min_length=1, max_length=32)
    downstream_asset_id: str | None = Field(default=None, max_length=32)
    downstream_line_id: str | None = Field(default=None, max_length=32)
    dependency_type: str = Field(default="feeds", max_length=48)
    criticality: str = Field(default="critical", max_length=32)


class _TagMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=64)
    asset_id: str = Field(min_length=1, max_length=32)
    zone_id: str = Field(min_length=1, max_length=32)
    metric_key: str = Field(min_length=1, max_length=32)
    source_protocol: str = Field(default="OPC_UA_LIVE", max_length=32)
    source_address: str = Field(min_length=1, max_length=128)
    unit: str = Field(min_length=1, max_length=32)
    nominal_value: float
    scale_factor: float = 1
    lo_limit: float | None = None
    hi_limit: float | None = None
    warn_lo: float | None = None
    warn_hi: float | None = None
    stale_after_s: int = Field(default=15, ge=1, le=86400)
    rule_code: Literal["R1", "R2", "R3", "R4", "R5", "R6", "R7"] | None = None

    @model_validator(mode="after")
    def validate_rule_limits(self):
        if self.rule_code in {"R1", "R4", "R5"} and self.lo_limit is None:
            raise ValueError("Selected rule requires a lower limit.")
        if self.rule_code in {"R2", "R3", "R5", "R6"} and self.hi_limit is None:
            raise ValueError("Selected rule requires an upper limit.")
        if self.lo_limit is not None and self.hi_limit is not None and self.lo_limit >= self.hi_limit:
            raise ValueError("Lower limit must be less than upper limit.")
        return self


class _OrderMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=48)
    line_id: str = Field(min_length=1, max_length=32)
    order_code: str = Field(min_length=1, max_length=64)
    customer_name: str = Field(min_length=1, max_length=120)
    product_name: str = Field(min_length=1, max_length=160)
    target_qty: int = Field(gt=0)
    completed_qty: int = Field(ge=0)
    due_utc: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=32)
    urgency_tier: str = Field(default="Standard", max_length=32)
    urgency_weight: float = Field(default=1, gt=0, le=100)
    revenue_per_hour: float = Field(default=0, ge=0, le=1_000_000_000)
    contribution_margin_per_hour: float | None = Field(default=None, ge=0, le=1_000_000_000)
    margin_basis_reference: str | None = Field(default=None, max_length=240)


class _MeterMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=48)
    meter_code: str = Field(min_length=1, max_length=64)
    asset_id: str | None = Field(default=None, max_length=32)
    line_id: str | None = Field(default=None, max_length=32)
    boundary_type: str = Field(default="line_feeder", max_length=48)
    supports_idle_calc: bool = True
    supports_mv: bool = True
    notes: str | None = Field(default=None, max_length=1000)


class _TariffMaster(_MasterRow):
    id: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=64)
    from_hour: int = Field(ge=0, le=23)
    to_hour: int = Field(ge=0, le=23)
    rate_per_kwh: float = Field(ge=0, le=1_000_000)


class _BaselineMaster(_MasterRow):
    line_id: str = Field(min_length=1, max_length=32)
    baseline_sec: float = Field(gt=0, le=1_000_000)
    target_sec: float = Field(gt=0, le=1_000_000)


class _SkillMaster(_MasterRow):
    code: str = Field(min_length=1, max_length=64)
    requires_certification: bool


class _AssetSkillMaster(_MasterRow):
    asset_id: str = Field(min_length=1, max_length=32)
    skill_code: str = Field(min_length=1, max_length=64)
    requires_loto: bool


class PlantMasterDataRequest(_MasterRow):
    zones: list[_ZoneMaster] = Field(default_factory=list, max_length=100)
    shifts: list[_ShiftMaster] = Field(default_factory=list, max_length=24)
    lines: list[_LineMaster] = Field(default_factory=list, max_length=100)
    assets: list[_AssetMaster] = Field(default_factory=list, max_length=300)
    dependencies: list[_DependencyMaster] = Field(default_factory=list, max_length=500)
    sensors: list[_TagMaster] = Field(default_factory=list, max_length=1000)
    orders: list[_OrderMaster] = Field(default_factory=list, max_length=500)
    meters: list[_MeterMaster] = Field(default_factory=list, max_length=500)
    tariffs: list[_TariffMaster] = Field(default_factory=list, max_length=100)
    line_baselines: list[_BaselineMaster] = Field(default_factory=list, max_length=100)
    skills: list[_SkillMaster] = Field(default_factory=list, max_length=300)
    asset_skills: list[_AssetSkillMaster] = Field(default_factory=list, max_length=300)


class ServiceAccountCreateRequest(_MasterRow):
    name: str = Field(min_length=2, max_length=120)
    source_domain: Literal["production", "utilities", "workforce", "ehs"]
    expires_at_utc: datetime


class ServiceAccountRotateRequest(BaseModel):
    expires_at_utc: datetime


class PayrollSettlementRequest(_MasterRow):
    settlement_id: str = Field(min_length=1, max_length=128)
    case_id: str = Field(min_length=1, max_length=36)
    action_code: str = Field(min_length=1, max_length=32)
    settled_hours: float = Field(gt=0, le=10000)
    settled_cost: float = Field(ge=0, le=100_000_000)
    currency_code: str = Field(min_length=3, max_length=8)
    source_reference: str = Field(min_length=1, max_length=160)
    settled_at_utc: datetime

    @model_validator(mode="after")
    def _settlement_timestamp_has_timezone(self) -> "PayrollSettlementRequest":
        if self.settled_at_utc.tzinfo is None:
            raise ValueError("settled_at_utc must include a timezone offset")
        return self


class PermitToWorkStatusRequest(_MasterRow):
    permit_id: str = Field(min_length=1, max_length=96)
    case_id: str | None = Field(default=None, max_length=36)
    zone_id: str | None = Field(default=None, max_length=32)
    line_id: str | None = Field(default=None, max_length=32)
    permit_type: str = Field(min_length=1, max_length=64)
    status: Literal["active", "suspended", "closed", "cancelled"]
    source_reference: str = Field(min_length=1, max_length=160)
    source_updated_at_utc: datetime
    expires_at_utc: datetime | None = None
    asset_id: str | None = Field(default=None, max_length=32)
    loto_state: Literal["verified_applied", "released", "unknown"] | None = None
    loto_observed_at_utc: datetime | None = None

    @model_validator(mode="after")
    def _permit_timestamp_has_timezone(self) -> "PermitToWorkStatusRequest":
        if self.source_updated_at_utc.tzinfo is None:
            raise ValueError("source_updated_at_utc must include a timezone offset")
        if self.expires_at_utc is not None and self.expires_at_utc.utcoffset() is None:
            raise ValueError("expires_at_utc must include a timezone offset")
        if (self.loto_state is None) != (self.loto_observed_at_utc is None):
            raise ValueError("LOTO state and observation time must be supplied together")
        if self.loto_observed_at_utc is not None and (
            self.loto_observed_at_utc.utcoffset() is None or self.loto_observed_at_utc > self.source_updated_at_utc
        ):
            raise ValueError("LOTO observation must include a timezone and cannot follow the permit update")
        if not (self.case_id or self.zone_id or self.line_id):
            raise ValueError("permit must be correlated to a case, zone, or line")
        return self


class EnergyMvWindowRequest(_MasterRow):
    mv_id: str = Field(min_length=1, max_length=36)
    line_id: str = Field(min_length=1, max_length=32)
    window_type: Literal["baseline", "post_action"]
    window_start_utc: datetime
    window_end_utc: datetime
    meter_boundary_id: str | None = Field(default=None, max_length=48)
    meter_kwh: float | None = Field(default=None, gt=0, le=100_000_000)
    meter_quality_flag: Literal["good", "degraded", "bad"] | None = None
    production_units: float | None = Field(default=None, gt=0, le=100_000_000)
    production_quality_flag: Literal["good", "degraded", "bad"] | None = None
    product_code: str | None = Field(default=None, max_length=64)
    shift_code: str | None = Field(default=None, max_length=32)
    production_rate_band: str | None = Field(default=None, max_length=32)
    source_reference: str = Field(min_length=1, max_length=160)

    @model_validator(mode="after")
    def _valid_window(self) -> "EnergyMvWindowRequest":
        if self.window_start_utc.tzinfo is None or self.window_end_utc.tzinfo is None:
            raise ValueError("M&V window timestamps must include timezone offsets")
        if self.window_end_utc <= self.window_start_utc:
            raise ValueError("M&V window end must be later than its start")
        return self


class PlantKnowledgeDocumentRequest(_MasterRow):
    document_code: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    version: int = Field(ge=1, le=10000)
    domain: Literal["utilities", "energy", "production", "workforce", "ehs"]
    title: str = Field(min_length=3, max_length=200)
    content: str = Field(min_length=40, max_length=50000)
    source_reference: str = Field(min_length=3, max_length=240)
    effective_from_utc: datetime

    @model_validator(mode="after")
    def _effective_date_has_timezone(self) -> "PlantKnowledgeDocumentRequest":
        if self.effective_from_utc.tzinfo is None:
            raise ValueError("effective_from_utc must include a timezone offset")
        return self


@router.post("/knowledge/documents")
def publish_plant_knowledge_document(
    body: PlantKnowledgeDocumentRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Publish a versioned plant SOP/reference for advisory retrieval in agent case memory."""
    from app.services.recovery_coordinator import _acquire_xact_lock

    plant = get_plant(db, plant_id)
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    _acquire_xact_lock(db, "knowledge_document", f"{plant_id}:{body.document_code.casefold()}")
    latest = db.scalar(select(PlantKnowledgeDocument).where(
        PlantKnowledgeDocument.plant_id == plant_id,
        func.lower(PlantKnowledgeDocument.document_code) == body.document_code.casefold(),
    ).order_by(PlantKnowledgeDocument.version.desc()).limit(1))
    if latest and body.version <= latest.version:
        raise HTTPException(status_code=409, detail="Document versions are immutable and must increase monotonically.")
    now = utcnow()
    effective_from = ensure_utc(body.effective_from_utc)
    if latest:
        latest.effective_to_utc = effective_from
        latest.is_active = effective_from > now
    row = PlantKnowledgeDocument(
        id=str(uuid.uuid4()), plant_id=plant_id, document_code=body.document_code.upper(),
        version=body.version, domain=body.domain, title=body.title, content=body.content,
        source_reference=body.source_reference, effective_from_utc=effective_from,
        is_active=True, is_synthetic=plant.is_synthetic, created_by_role=actor.role,
        created_by_name=actor.actor_name, created_at_utc=now,
    )
    db.add(row)
    db.commit()
    return {"id": row.id, "document_code": row.document_code, "version": row.version, "status": "published", "is_synthetic": row.is_synthetic}


@router.get("/knowledge/documents")
def list_plant_knowledge_documents(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    rows = db.scalars(select(PlantKnowledgeDocument).where(
        PlantKnowledgeDocument.plant_id == plant_id,
        *([] if plant.is_synthetic else [PlantKnowledgeDocument.is_synthetic.is_(False)]),
    ).order_by(PlantKnowledgeDocument.document_code, PlantKnowledgeDocument.version.desc())).all()
    return {
        "plant_id": plant_id,
        "documents": [
            {"id": d.id, "document_code": d.document_code, "version": d.version, "domain": d.domain,
             "title": d.title, "source_reference": d.source_reference, "effective_from_utc": ensure_utc(d.effective_from_utc).isoformat(),
             "effective_to_utc": ensure_utc(d.effective_to_utc).isoformat() if d.effective_to_utc else None,
             "is_active": d.is_active, "is_synthetic": d.is_synthetic}
            for d in rows
        ],
    }


@router.post("/integrations/energy/mv-windows")
def ingest_energy_mv_window(
    body: EnergyMvWindowRequest,
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Join authenticated meter and MES evidence for comparable energy M&V windows."""
    from app.models import MeterBoundary
    from app.services.recovery_coordinator import _acquire_xact_lock
    from app.services.agents.energy_agent import evaluate_energy_mv

    if actor.auth_mode != "service_account" or actor.service_scope not in {"utilities", "production"} or not actor.subject:
        raise HTTPException(status_code=403, detail="M&V windows require a plant-bound utilities or production service account.")
    plant = get_plant(db, plant_id)
    _reject_live_feed_to_synthetic_plant(plant, actor)
    mv = db.scalar(select(EnergyBaselineMv).where(EnergyBaselineMv.id == body.mv_id))
    if not mv:
        raise HTTPException(status_code=404, detail="M&V record was not found for the authenticated plant.")
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == mv.case_id, IncidentCase.plant_id == plant_id))
    line = db.scalar(select(ProductionLine).where(ProductionLine.id == body.line_id, ProductionLine.plant_id == plant_id))
    if not case or not line or mv.line_id != body.line_id:
        raise HTTPException(status_code=404, detail="M&V case and line must belong to the authenticated plant and match the record.")
    from app.models import WorkAction
    completed_energy_actions = db.scalars(select(WorkAction).where(
        WorkAction.case_id == case.id,
        WorkAction.domain.in_(["energy", "utilities"]),
        WorkAction.status == "Completed",
    ).order_by(WorkAction.completed_at_utc.desc())).all()
    if not completed_energy_actions or not completed_energy_actions[0].started_at_utc or not completed_energy_actions[0].completed_at_utc:
        raise HTTPException(status_code=409, detail="Comparable M&V windows require a completed energy action with start and completion timestamps.")
    line_baseline = db.scalar(select(LineBaselineSec).where(
        LineBaselineSec.plant_id == plant_id,
        LineBaselineSec.line_id == body.line_id,
    ))
    if not plant.is_synthetic and (
        not line_baseline
        or line_baseline.agreement_status != "customer_agreed"
        or not line_baseline.effective_from_utc
        or ensure_utc(line_baseline.effective_from_utc) > ensure_utc(body.window_start_utc)
    ):
        raise HTTPException(status_code=409, detail="Live M&V requires an effective customer-agreed line baseline before the comparison window.")
    start, end = body.window_start_utc, body.window_end_utc
    if actor.service_scope == "utilities":
        require_ingestion_scope(actor, "utilities")
        if body.meter_kwh is None or not body.meter_boundary_id or not body.meter_quality_flag:
            raise HTTPException(status_code=422, detail="Utilities evidence requires meter boundary, kWh, and quality flag.")
        boundary = db.scalar(select(MeterBoundary).where(
            MeterBoundary.plant_id == plant_id,
            MeterBoundary.id == body.meter_boundary_id,
            MeterBoundary.line_id == body.line_id,
            MeterBoundary.supports_mv.is_(True),
        ))
        if not boundary:
            raise HTTPException(status_code=422, detail="Meter boundary must be an M&V-capable meter mapped to this line.")
        if mv.meter_boundary_id and boundary.id != mv.meter_boundary_id:
            raise HTTPException(status_code=422, detail="Meter boundary must match the boundary assigned to this M&V record.")
    else:
        require_ingestion_scope(actor, "production")
        if body.production_units is None or not body.production_quality_flag or not body.product_code or not body.shift_code or not body.production_rate_band:
            raise HTTPException(status_code=422, detail="Production evidence requires units, quality, product, shift, and rate band.")
    _acquire_xact_lock(db, "energy_mv_window", f"{plant_id}:{body.mv_id}:{body.window_type}")
    row = db.scalar(select(EnergyMvWindowEvidence).where(
        EnergyMvWindowEvidence.mv_id == body.mv_id,
        EnergyMvWindowEvidence.window_type == body.window_type,
    ))
    if row and (ensure_utc(row.window_start_utc) != ensure_utc(start) or ensure_utc(row.window_end_utc) != ensure_utc(end)):
        raise HTTPException(status_code=409, detail="Meter and production evidence must use the same exact comparison window.")
    if row is None:
        row = EnergyMvWindowEvidence(
            id=str(uuid.uuid4()), plant_id=plant_id, case_id=case.id, mv_id=mv.id,
            line_id=line.id, window_type=body.window_type, window_start_utc=start,
            window_end_utc=end, is_synthetic=False,
        )
        db.add(row)
    if actor.service_scope == "utilities":
        if row.meter_service_account_id:
            same = row.meter_kwh == body.meter_kwh and row.meter_boundary_id == body.meter_boundary_id and row.meter_quality_flag == body.meter_quality_flag
            if not same:
                raise HTTPException(status_code=409, detail="Meter evidence already exists for this window with different values.")
        else:
            row.meter_boundary_id = body.meter_boundary_id
            row.meter_kwh = body.meter_kwh
            row.meter_quality_flag = body.meter_quality_flag
            row.meter_source_reference = body.source_reference
            row.meter_service_account_id = actor.subject
    else:
        if row.production_service_account_id:
            same = (row.production_units == body.production_units and row.product_code == body.product_code and row.shift_code == body.shift_code and row.production_rate_band == body.production_rate_band and row.production_quality_flag == body.production_quality_flag)
            if not same:
                raise HTTPException(status_code=409, detail="Production evidence already exists for this window with different values.")
        else:
            row.production_units = body.production_units
            row.production_quality_flag = body.production_quality_flag
            row.product_code = body.product_code
            row.shift_code = body.shift_code
            row.production_rate_band = body.production_rate_band
            row.production_source_reference = body.source_reference
            row.production_service_account_id = actor.subject
    row.received_at_utc = utcnow()
    db.flush()
    baseline_and_post = db.scalars(select(EnergyMvWindowEvidence).where(
        EnergyMvWindowEvidence.mv_id == body.mv_id,
        EnergyMvWindowEvidence.window_type.in_(["baseline", "post_action"]),
    )).all()
    complete = len(baseline_and_post) == 2 and all(
        w.meter_service_account_id and w.production_service_account_id for w in baseline_and_post
    )
    if complete:
        evaluate_energy_mv(db, mv.id, now_utc=utcnow(), plant_id=plant_id, expected_plant_id=plant_id, trigger_kind="matched_window_ingested")
    db.commit()
    return {
        "status": "evaluated" if complete else "evidence_recorded",
        "mv_id": mv.id,
        "window_type": body.window_type,
        "meter_evidence_present": bool(row.meter_service_account_id),
        "production_evidence_present": bool(row.production_service_account_id),
        "result_status": mv.status,
        "result_reason": mv.rejection_reason,
    }


@router.post("/integrations/ehs/permits")
def ingest_permit_to_work_status(
    body: PermitToWorkStatusRequest,
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Ingest read-only permit lifecycle status; it cannot clear a hazard or authorize work."""
    from app.services.recovery_coordinator import _acquire_xact_lock

    plant = get_plant(db, plant_id)
    require_ingestion_scope(actor, "ehs")
    if actor.auth_mode != "service_account" or not actor.subject:
        raise HTTPException(status_code=403, detail="Permit status requires a plant-bound EHS service account.")
    _reject_live_feed_to_synthetic_plant(plant, actor)
    if body.case_id:
        case = db.scalar(select(IncidentCase).where(IncidentCase.id == body.case_id, IncidentCase.plant_id == plant_id))
        if not case:
            raise HTTPException(status_code=404, detail="Case was not found in the authenticated plant.")
    if body.zone_id and not db.scalar(select(Zone.id).where(Zone.id == body.zone_id, Zone.plant_id == plant_id)):
        raise HTTPException(status_code=404, detail="Zone was not found in the authenticated plant.")
    if body.line_id and not db.scalar(select(ProductionLine.id).where(ProductionLine.id == body.line_id, ProductionLine.plant_id == plant_id)):
        raise HTTPException(status_code=404, detail="Line was not found in the authenticated plant.")
    if body.asset_id and not db.scalar(select(UtilityAsset.id).where(UtilityAsset.id == body.asset_id, UtilityAsset.plant_id == plant_id)):
        raise HTTPException(status_code=404, detail="Asset was not found in the authenticated plant.")
    _acquire_xact_lock(db, "ptw", f"{plant_id}:{body.permit_id}")
    current = db.scalar(select(PermitToWorkStatus).where(
        PermitToWorkStatus.plant_id == plant_id,
        PermitToWorkStatus.permit_id == body.permit_id,
    ))
    source_ts = body.source_updated_at_utc
    if current and source_ts < current.source_updated_at_utc:
        raise HTTPException(status_code=409, detail="Out-of-order permit status update rejected.")
    if current and source_ts == current.source_updated_at_utc:
        same = all(
            getattr(current, field) == getattr(body, field)
            for field in ("status", "source_reference", "case_id", "zone_id", "line_id", "permit_type")
        )
        if "expires_at_utc" in body.model_fields_set:
            same = same and current.expires_at_utc == body.expires_at_utc
        for field in ("asset_id", "loto_state", "loto_observed_at_utc"):
            if field in body.model_fields_set:
                same = same and getattr(current, field) == getattr(body, field)
        if same:
            return {"status": "duplicate", "permit_id": body.permit_id, "safety_clearance_asserted": False}
        raise HTTPException(status_code=409, detail="Conflicting permit status update at the same source timestamp.")
    if current is None:
        current = PermitToWorkStatus(
            id=str(uuid.uuid4()), plant_id=plant_id, permit_id=body.permit_id,
            service_account_id=actor.subject, is_synthetic=False,
        )
        db.add(current)
    current.case_id = body.case_id
    current.zone_id = body.zone_id
    current.line_id = body.line_id
    current.permit_type = body.permit_type
    current.status = body.status
    current.source_reference = body.source_reference
    current.source_updated_at_utc = source_ts
    if "expires_at_utc" in body.model_fields_set:
        current.expires_at_utc = body.expires_at_utc
    if "asset_id" in body.model_fields_set:
        current.asset_id = body.asset_id
    current.loto_state = body.loto_state
    current.loto_observed_at_utc = body.loto_observed_at_utc
    current.service_account_id = actor.subject
    current.is_synthetic = False
    current.received_at_utc = utcnow()
    db.flush()
    if body.case_id:
        from app.services.impact_ledger import recalculate_case_impact_ledger
        case = db.get(IncidentCase, body.case_id)
        if case:
            recalculate_case_impact_ledger(db, case=case)
    live_bus.emit_durable(
        db, event_type="permit_status_changed",
        data={"plant_id": plant_id, "permit_id": body.permit_id, "status": body.status, "case_id": body.case_id, "safety_clearance_asserted": False},
        plant_id=plant_id, case_id=body.case_id,
    )
    db.commit()
    return {"status": "accepted", "permit_id": body.permit_id, "safety_clearance_asserted": False, "hazard_clearance_performed": False}


@router.post("/integrations/workforce/payroll-settlements")
def ingest_payroll_settlement(
    body: PayrollSettlementRequest,
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Record aggregate settlement from a plant-bound workforce service account."""
    from app.models import WorkAction
    from app.services.recovery_coordinator import _acquire_xact_lock
    from app.services.impact_ledger import recalculate_case_impact_ledger

    plant = get_plant(db, plant_id)
    require_ingestion_scope(actor, "workforce")
    if actor.auth_mode != "service_account" or not actor.subject:
        raise HTTPException(status_code=403, detail="Payroll settlement requires a plant-bound workforce service account.")
    _reject_live_feed_to_synthetic_plant(plant, actor)
    if body.currency_code.upper() != plant.currency_code.upper():
        raise HTTPException(status_code=422, detail="Settlement currency must match the plant currency.")
    case = db.scalar(select(IncidentCase).where(IncidentCase.id == body.case_id, IncidentCase.plant_id == plant_id))
    action = db.scalar(select(WorkAction).where(
        WorkAction.case_id == body.case_id,
        WorkAction.action_code == body.action_code,
    ))
    if not case or not action:
        raise HTTPException(status_code=404, detail="Case/action was not found in the authenticated plant.")
    if action.status != "Completed":
        raise HTTPException(status_code=409, detail="Payroll settlement can only reference a completed workforce action.")
    if action.domain != "workforce":
        raise HTTPException(status_code=422, detail="Settlement action must belong to the workforce domain.")
    action_approved = db.scalar(select(ApprovalRecord.id).where(
        ApprovalRecord.case_id == case.id,
        ApprovalRecord.action_id == action.id,
        ApprovalRecord.status == "Approved",
    ))
    if not action_approved:
        raise HTTPException(status_code=409, detail="Payroll settlement must reference an approved workforce action.")
    _acquire_xact_lock(db, "payroll_settlement", f"{plant_id}:{body.settlement_id}")
    existing = db.scalar(select(PayrollSettlement).where(
        PayrollSettlement.plant_id == plant_id,
        PayrollSettlement.settlement_id == body.settlement_id,
    ))
    if existing:
        same = (
            existing.case_id == body.case_id
            and existing.action_code == body.action_code
            and existing.settled_hours == body.settled_hours
            and existing.settled_cost == body.settled_cost
            and existing.currency_code == body.currency_code.upper()
            and existing.source_reference == body.source_reference
        )
        if not same:
            raise HTTPException(status_code=409, detail="Settlement ID was already used for different settlement data.")
        return {"status": "duplicate", "settlement_id": existing.settlement_id, "case_id": existing.case_id}
    settlement = PayrollSettlement(
        id=str(uuid.uuid4()), plant_id=plant_id, case_id=case.id, action_code=action.action_code,
        settlement_id=body.settlement_id, settled_hours=body.settled_hours, settled_cost=body.settled_cost,
        currency_code=body.currency_code.upper(), source_reference=body.source_reference,
        settled_at_utc=body.settled_at_utc, service_account_id=actor.subject,
        is_synthetic=False,
    )
    db.add(settlement)
    db.flush()
    recalculate_case_impact_ledger(db, case=case)
    db.commit()
    live_bus.emit_durable(db, event_type="case_updated", data={"plant_id": plant_id, "case_id": case.id, "case_code": case.case_code}, plant_id=plant_id, case_id=case.id)
    db.commit()
    return {"status": "accepted", "settlement_id": settlement.settlement_id, "case_id": case.id}


@router.post("/integrations/service-accounts")
def create_integration_service_account(
    body: ServiceAccountCreateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Create a one-time-view, plant-bound credential for one source event domain."""
    plant = get_plant(db, plant_id)
    if actor.auth_mode != "oidc" or plant.is_synthetic:
        raise HTTPException(status_code=403, detail="Service accounts require OIDC and a non-synthetic plant.")
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    prefix = f"sp_ingest_{secrets.token_hex(6)}"
    token = f"{prefix}.{secrets.token_urlsafe(32)}"
    account = IntegrationServiceAccount(
        id=str(uuid.uuid4()),
        plant_id=plant_id,
        name=body.name,
        source_domain=body.source_domain,
        token_prefix=prefix,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        created_by_role=actor.role,
        created_by_name=actor.actor_name,
        expires_at_utc=ensure_utc(body.expires_at_utc),
    )
    db.add(account)
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="integration_service_account_created",
        message=f"Created {body.source_domain} ingestion service account '{body.name}'.",
        details={"service_account_id": account.id, "source_domain": body.source_domain, "token_prefix": prefix},
    )
    db.commit()
    return {
        "id": account.id,
        "plant_id": plant_id,
        "name": account.name,
        "source_domain": account.source_domain,
        "token": token,
        "token_display": "shown_once",
        "header": "X-SmartPlant-Service-Token",
        "active": True,
    }


@router.get("/integrations/service-accounts")
def list_integration_service_accounts(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    accounts = db.scalars(
        select(IntegrationServiceAccount).where(IntegrationServiceAccount.plant_id == plant_id)
        .order_by(IntegrationServiceAccount.created_at_utc.desc())
    ).all()
    return {
        "plant_id": plant_id,
        "accounts": [
            {
                "id": row.id,
                "name": row.name,
                "source_domain": row.source_domain,
                "token_prefix": row.token_prefix,
                "active": row.is_active,
                "created_at_utc": row.created_at_utc.isoformat(),
                "revoked_at_utc": row.revoked_at_utc.isoformat() if row.revoked_at_utc else None,
                "expires_at_utc": row.expires_at_utc.isoformat(),
                "last_used_at_utc": row.last_used_at_utc.isoformat() if row.last_used_at_utc else None,
            }
            for row in accounts
        ],
    }


@router.delete("/integrations/service-accounts/{account_id}")
def revoke_integration_service_account(
    account_id: str,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    if actor.auth_mode != "oidc":
        raise HTTPException(status_code=403, detail="Service account revocation requires OIDC.")
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    account = db.get(IntegrationServiceAccount, account_id)
    if not account or account.plant_id != plant_id:
        raise HTTPException(status_code=404, detail="Service account not found for plant.")
    if account.is_active:
        account.is_active = False
        account.revoked_at_utc = utcnow()
        log_audit(
            db,
            plant_id=plant_id,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            kind="integration_service_account_revoked",
            message=f"Revoked ingestion service account '{account.name}'.",
            details={"service_account_id": account.id, "source_domain": account.source_domain},
        )
        db.commit()
    return {"id": account.id, "active": account.is_active, "revoked_at_utc": account.revoked_at_utc.isoformat() if account.revoked_at_utc else None}


@router.post("/integrations/service-accounts/{account_id}/rotate")
def rotate_integration_service_account(
    account_id: str,
    body: ServiceAccountRotateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    if actor.auth_mode != "oidc":
        raise HTTPException(status_code=403, detail="Service account rotation requires OIDC.")
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    old = db.get(IntegrationServiceAccount, account_id)
    if not old or old.plant_id != plant_id or not old.is_active:
        raise HTTPException(status_code=404, detail="Active service account not found for plant.")
    expires = ensure_utc(body.expires_at_utc)
    if expires <= utcnow():
        raise HTTPException(status_code=422, detail="Replacement expiry must be in the future.")
    prefix = f"sp_ingest_{secrets.token_hex(6)}"
    token = f"{prefix}.{secrets.token_urlsafe(32)}"
    replacement = IntegrationServiceAccount(
        id=str(uuid.uuid4()), plant_id=plant_id, name=old.name, source_domain=old.source_domain,
        token_prefix=prefix, token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        created_by_role=actor.role, created_by_name=actor.actor_name, expires_at_utc=expires,
        rotated_from_id=old.id,
    )
    old.expires_at_utc = min(ensure_utc(old.expires_at_utc), utcnow() + timedelta(minutes=15))
    db.add(replacement)
    log_audit(db, plant_id=plant_id, actor_role=actor.role, actor_name=actor.actor_name,
              kind="integration_service_account_rotated", message=f"Rotated ingestion service account '{old.name}'.",
              details={"old_account_id": old.id, "replacement_account_id": replacement.id, "source_domain": old.source_domain})
    db.commit()
    return {"id": replacement.id, "rotated_from_id": old.id, "source_domain": replacement.source_domain, "token": token, "token_display": "shown_once", "expires_at_utc": expires.isoformat()}


@router.put("/integrations/master-data")
async def upsert_plant_master_data(
    request: Request,
    body: PlantMasterDataRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Provision plant-owned configuration required by live, read-only connectors."""
    plant = get_plant(db, plant_id)
    if actor.auth_mode != "oidc" or plant.is_synthetic:
        raise HTTPException(status_code=403, detail="Master-data provisioning requires OIDC and a non-synthetic plant.")
    try:
        assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    except HTTPException:
        raise
    raw = await request.body()
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Master-data payload must be between 1 byte and 2 MiB.")
    if not any((body.zones, body.shifts, body.lines, body.assets, body.dependencies, body.sensors, body.orders, body.meters, body.tariffs, body.line_baselines, body.skills, body.asset_skills)):
        raise HTTPException(status_code=422, detail="At least one master-data collection must contain rows.")
    data = body.model_dump(mode="python")
    collections: dict[str, tuple[Any, str]] = {
        "zones": (Zone, "id"), "shifts": (Shift, "id"), "lines": (ProductionLine, "id"), "assets": (UtilityAsset, "id"),
        "sensors": (TagMapping, "id"), "orders": (ProductionOrder, "id"), "meters": (MeterBoundary, "id"),
        "tariffs": (TariffSchedule, "id"),
    }
    for name, (_model, key) in collections.items():
        id_list = [row[key] for row in data[name]]
        if len(id_list) != len(set(id_list)):
            raise HTTPException(status_code=422, detail=f"Duplicate IDs found in {name} collection.")

    incoming = {name: {row["id"] for row in data[name]} for name in collections}
    existing_by_name: dict[str, dict[str, Any]] = {}
    foreign_ids: dict[str, set[str]] = {}
    for name, (model, _) in collections.items():
        id_set = incoming[name]
        rows = db.scalars(select(model).where(model.id.in_(id_set))).all() if id_set else []
        existing_by_name[name] = {row.id: row for row in rows if row.plant_id == plant_id}
        foreign_ids[name] = {row.id for row in rows if row.plant_id != plant_id}
        if foreign_ids[name]:
            raise HTTPException(status_code=422, detail=f"One or more {name} IDs belong to another plant.")

    def owned_ids(model: Any, ids: set[str]) -> set[str]:
        if not ids:
            return set()
        return set(db.scalars(select(model.id).where(model.plant_id == plant_id, model.id.in_(ids))).all())

    known_zones = owned_ids(Zone, incoming["zones"] | {r["zone_id"] for r in data["lines"] + data["assets"] + data["sensors"]})
    known_lines = owned_ids(ProductionLine, incoming["lines"] | {r["line_id"] for r in data["orders"]} | {r["line_id"] for r in data["meters"] if r["line_id"]} | {r["line_id"] for r in data["line_baselines"]})
    referenced_line_ids = incoming["lines"] | {r["line_id"] for r in data["orders"]} | {r["line_id"] for r in data["meters"] if r["line_id"]} | {r["line_id"] for r in data["line_baselines"]}
    existing_lines = db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id, ProductionLine.id.in_(referenced_line_ids))).all() if referenced_line_ids else []
    synthetic_line_ids = {line.id for line in existing_lines if line.is_synthetic}
    known_lines -= synthetic_line_ids - incoming["lines"]
    known_assets = owned_ids(UtilityAsset, incoming["assets"] | {r["asset_id"] for r in data["sensors"]} | {r["upstream_asset_id"] for r in data["dependencies"]} | {r["downstream_asset_id"] for r in data["dependencies"] if r["downstream_asset_id"]} | {r["asset_id"] for r in data["meters"] if r["asset_id"]})
    from app.services.recovery_coordinator import _acquire_xact_lock

    _acquire_xact_lock(db, "skill_master", plant_id)
    skills_by_code = {row.code: row for row in db.scalars(select(SkillDefinition).where(
        SkillDefinition.plant_id == plant_id,
    ))}
    skill_codes = [canonical_skill_code(row["code"]) for row in data["skills"]]
    requirement_assets = [row["asset_id"] for row in data["asset_skills"]]
    if len(skill_codes) != len(set(skill_codes)) or len(requirement_assets) != len(set(requirement_assets)):
        raise HTTPException(status_code=422, detail="Duplicate skill codes or asset requirements.")
    available_assets = known_assets | owned_ids(UtilityAsset, set(requirement_assets))
    for item in data["asset_skills"]:
        if item["asset_id"] not in available_assets or canonical_skill_code(item["skill_code"]) not in set(skill_codes) | skills_by_code.keys():
            raise HTTPException(status_code=422, detail="Asset skill requirements must reference known plant assets and skills.")
    ref_errors: list[str] = []
    for row in data["lines"]:
        if row["zone_id"] not in known_zones:
            ref_errors.append(f"Line {row['id']} references an unknown zone.")
    for row in data["assets"]:
        if row["zone_id"] not in known_zones:
            ref_errors.append(f"Asset {row['id']} references an unknown zone.")
    for row in data["zones"]:
        if row["line_id"] and row["line_id"] not in known_lines:
            ref_errors.append(f"Zone {row['id']} references an unknown line.")
    for row in data["sensors"]:
        if row["asset_id"] not in known_assets or row["zone_id"] not in known_zones:
            ref_errors.append(f"Sensor {row['id']} references an unknown asset or zone.")
        if "SIM" in row["source_protocol"].upper():
            ref_errors.append(f"Sensor {row['id']} cannot use a synthetic source protocol in a live plant.")
    for row in data["orders"]:
        if row["line_id"] not in known_lines:
            ref_errors.append(f"Order {row['id']} references an unknown line.")
        try:
            row["due_utc"] = datetime.fromisoformat(row["due_utc"].replace("Z", "+00:00"))
            if row["due_utc"].tzinfo is None:
                raise ValueError("timezone required")
        except ValueError:
            ref_errors.append(f"Order {row['id']} due_utc must be an ISO-8601 timestamp with timezone.")
    baseline_lines = [row["line_id"] for row in data["line_baselines"]]
    if len(baseline_lines) != len(set(baseline_lines)):
        ref_errors.append("Only one baseline row per line is allowed in an upload.")
    for row in data["line_baselines"]:
        if row["line_id"] not in known_lines:
            ref_errors.append(f"Baseline references unknown line {row['line_id']}.")
    dependency_edges = [
        (row["upstream_asset_id"], row["downstream_asset_id"], row["downstream_line_id"])
        for row in data["dependencies"]
    ]
    if len(dependency_edges) != len(set(dependency_edges)):
        ref_errors.append("Duplicate dependency edges are not allowed in one upload.")
    for row in data["dependencies"]:
        if (row["downstream_asset_id"] is None) == (row["downstream_line_id"] is None):
            ref_errors.append("Each dependency must specify exactly one downstream asset or line.")
        if row["upstream_asset_id"] not in known_assets or (row["downstream_asset_id"] and row["downstream_asset_id"] not in known_assets) or (row["downstream_line_id"] and row["downstream_line_id"] not in known_lines):
            ref_errors.append("Dependency references an unknown asset or line.")
    for row in data["meters"]:
        if (row["asset_id"] is None) == (row["line_id"] is None):
            ref_errors.append(f"Meter {row['id']} must map to exactly one asset or line.")
        if (row["asset_id"] and row["asset_id"] not in known_assets) or (row["line_id"] and row["line_id"] not in known_lines):
            ref_errors.append(f"Meter {row['id']} references an unknown asset or line.")
    if ref_errors:
        raise HTTPException(status_code=422, detail={"message": "Master-data references failed validation; no rows were imported.", "errors": ref_errors[:50], "error_count": len(ref_errors)})

    now = utcnow()
    counts: dict[str, dict[str, int]] = {}
    field_sets: dict[str, tuple[Any, tuple[str, ...]]] = {
        "zones": (Zone, ("id", "name", "kind", "gx", "gy", "line_id")),
        "shifts": (Shift, ("id", "name", "start_hour", "end_hour", "label")),
        "lines": (ProductionLine, ("id", "short_code", "name", "zone_id", "required_crew", "rated_uph", "base_kw", "standby_frac", "uses_compressed_air", "unit_name")),
        "assets": (UtilityAsset, ("id", "name", "zone_id", "asset_type", "rated_kw", "owner_role")),
        "sensors": (TagMapping, ("id", "asset_id", "zone_id", "metric_key", "source_protocol", "source_address", "unit", "nominal_value", "scale_factor", "lo_limit", "hi_limit", "warn_lo", "warn_hi", "stale_after_s")),
        "orders": (ProductionOrder, ("id", "line_id", "order_code", "customer_name", "product_name", "target_qty", "completed_qty", "due_utc", "status", "urgency_tier", "urgency_weight", "revenue_per_hour", "contribution_margin_per_hour", "margin_basis_reference")),
        "meters": (MeterBoundary, ("id", "meter_code", "asset_id", "line_id", "boundary_type", "supports_idle_calc", "supports_mv", "notes")),
        "tariffs": (TariffSchedule, ("id", "name", "from_hour", "to_hour", "rate_per_kwh")),
    }
    for name, (model, fields) in field_sets.items():
        counts[name] = {"inserted": 0, "updated": 0}
        for row in data[name]:
            current = existing_by_name[name].get(row["id"])
            if current is None:
                current = model(plant_id=plant_id, **{field: row[field] for field in fields})
                db.add(current)
                counts[name]["inserted"] += 1
                if name == "lines":
                    current.status = "unknown"
            else:
                for field in fields:
                    setattr(current, field, row[field])
            if name == "sensors" and row["rule_code"] is not None:
                current.rule_code = row["rule_code"]
                counts[name]["updated"] += 1
            if name in {"lines", "orders"}:
                current.is_synthetic = False
            elif name == "tariffs":
                # Model rows have no synthetic marker; only explicitly uploaded values are used for live plants.
                pass
        # Flush parent rows before their dependants; ORM mappings have no relationships.
        db.flush()
    counts["skills"] = {"inserted": 0, "updated": 0}
    for item, code in zip(data["skills"], skill_codes, strict=True):
        skill = skills_by_code.get(code)
        if skill is None:
            skill = SkillDefinition(plant_id=plant_id, code=code)
            skills_by_code[code] = skill
            db.add(skill)
            counts["skills"]["inserted"] += 1
        else:
            counts["skills"]["updated"] += 1
        skill.requires_certification = item["requires_certification"]
    db.flush()
    counts["asset_skills"] = {"inserted": 0, "updated": 0}
    for item in data["asset_skills"]:
        requirement = db.scalar(select(AssetSkillRequirement).where(
            AssetSkillRequirement.plant_id == plant_id, AssetSkillRequirement.asset_id == item["asset_id"],
        ))
        if requirement is None:
            requirement = AssetSkillRequirement(plant_id=plant_id, asset_id=item["asset_id"])
            db.add(requirement)
            counts["asset_skills"]["inserted"] += 1
        else:
            counts["asset_skills"]["updated"] += 1
        requirement.skill_definition_id = skills_by_code[canonical_skill_code(item["skill_code"])].id
        requirement.requires_loto = item["requires_loto"]
    counts["line_baselines"] = {"inserted": 0, "updated": 0}
    for row in data["line_baselines"]:
        current = db.scalar(select(LineBaselineSec).where(LineBaselineSec.plant_id == plant_id, LineBaselineSec.line_id == row["line_id"]))
        if current is None:
            db.add(LineBaselineSec(
                plant_id=plant_id,
                line_id=row["line_id"],
                baseline_sec=row["baseline_sec"],
                target_sec=row["target_sec"],
                history_30d=[],
                agreement_status="unreviewed",
                baseline_source="master_data_import",
            ))
            counts["line_baselines"]["inserted"] += 1
        else:
            current.baseline_sec = row["baseline_sec"]
            current.target_sec = row["target_sec"]
            current.agreement_status = "unreviewed"
            current.baseline_source = "master_data_import"
            current.evidence_reference = None
            current.customer_agreed_by = None
            current.customer_agreed_at_utc = None
            current.effective_from_utc = None
            counts["line_baselines"]["updated"] += 1
    # Dependency rows have no external ID; update an identical edge or insert it.
    existing_dependencies = db.scalars(select(AssetDependency).where(AssetDependency.plant_id == plant_id)).all()
    counts["dependencies"] = {"inserted": 0, "updated": 0}
    for row in data["dependencies"]:
        current = next((dep for dep in existing_dependencies if dep.upstream_asset_id == row["upstream_asset_id"] and dep.downstream_asset_id == row["downstream_asset_id"] and dep.downstream_line_id == row["downstream_line_id"]), None)
        if current is None:
            db.add(AssetDependency(plant_id=plant_id, **row))
            counts["dependencies"]["inserted"] += 1
        else:
            current.dependency_type = row["dependency_type"]
            current.criticality = row["criticality"]
            counts["dependencies"]["updated"] += 1
    plant.config_version += 1
    digest = hashlib.sha256(raw).hexdigest()
    log_audit(db, plant_id=plant_id, actor_role=actor.role, actor_name=actor.actor_name,
              actor_issuer=actor.issuer, actor_subject=actor.subject, kind="plant_master_data_upsert",
              message="Plant master data provisioned for live operational connectors.",
              details={"counts": counts, "sha256": digest, "source_mode": "live", "omitted_rows_deleted": False}, at_utc=now)
    live_bus.emit_durable(db, event_type="plant_master_data_updated", data={"plant_id": plant_id, "config_version": plant.config_version, "counts": counts}, plant_id=plant_id)
    db.commit()
    return {"plant_id": plant_id, "config_version": plant.config_version, "counts": counts, "omitted_rows_deleted": False, "sha256": digest}


@router.post("/integrations/imports/workforce-roster-csv")
async def import_workforce_roster_csv(
    request: Request,
    source_system: str = Query(default="hrms_csv", min_length=1, max_length=48, pattern=r"^[A-Za-z0-9_.-]+$"),
    plant_id: str = Depends(resolve_ingestion_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_ingestion_actor),
) -> dict[str, Any]:
    """Upsert a bounded, privacy-minimized HRMS roster into a configured live plant."""
    plant = get_plant(db, plant_id)
    require_ingestion_scope(actor, "workforce")
    if actor.auth_mode not in {"oidc", "service_account"} or plant.is_synthetic:
        raise HTTPException(status_code=403, detail="HRMS roster imports require an authenticated live-plant identity.")
    if actor.role not in {"Workforce Coordinator", "Plant Manager"}:
        raise HTTPException(status_code=403, detail="Workforce Coordinator or Plant Manager role required.")

    raw = await request.body()
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Roster CSV must be between 1 byte and 2 MiB.")
    try:
        decoded = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(decoded, newline=""), strict=True)
        headers = [str(header or "").strip() for header in (reader.fieldnames or [])]
        reader.fieldnames = headers
    except (UnicodeDecodeError, csv.Error) as exc:
        raise HTTPException(status_code=400, detail="Roster CSV must be valid UTF-8 CSV.") from exc

    required = {"employee_id", "role", "department", "shift_id", "employment_type",
                "ot_week_hours", "rest_hours_as_of_utc", "ot_week_as_of_utc", "active", "weekly_off"}
    optional = {
        "line_id", "vendor_id", "active", "weekly_off", "ot_week_hours",
        "hours_since_last_shift", "skills", "loto_valid_until", "certifications",
        "last_shift_end_utc", "rest_hours_as_of_utc", "ot_week_as_of_utc",
        "recovery_assignable_minutes", "recovery_capacity_as_of_utc",
    }
    if len(headers) != len(set(headers)) or not required.issubset(headers) or set(headers) - required - optional:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "CSV headers do not match the workforce roster contract.",
                "required_headers": sorted(required),
                "optional_headers": sorted(optional),
            },
        )

    received = utcnow()

    def timestamp(row, field):
        raw_time = (row.get(field) or "").strip()
        if not raw_time:
            return None
        value = datetime.fromisoformat(raw_time)
        if value.tzinfo is None or not received - timedelta(days=1) <= value <= received:
            raise ValueError(f"{field} must be timezone-aware and within the past 24 hours")
        return value

    def parse_bool(value: str | None, *, default: bool) -> bool:
        normalized = (value or "").strip().lower()
        if not normalized:
            return default
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
        raise ValueError("expected true/false")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    errors: list[dict[str, Any]] = []
    try:
        for row_number, row in enumerate(reader, start=2):
            if len(rows) >= 2000:
                raise HTTPException(status_code=413, detail="Roster CSV is limited to 2,000 rows.")
            if None in row:
                errors.append({"row": row_number, "error": "too_many_columns"})
                continue
            employee_id = (row.get("employee_id") or "").strip()
            shift_id = (row.get("shift_id") or "").strip()
            employment_type = (row.get("employment_type") or "").strip().lower()
            try:
                if not employee_id or len(employee_id) > 16:
                    raise ValueError("employee_id must contain 1-16 characters")
                if employee_id in seen_ids:
                    raise ValueError("duplicate employee_id in upload")
                if not shift_id or len(shift_id) > 16:
                    raise ValueError("shift_id must contain 1-16 characters")
                if employment_type not in {"direct", "contractor"}:
                    raise ValueError("employment_type must be direct or contractor")
                vendor_id = (row.get("vendor_id") or "").strip() or None
                if employment_type == "contractor" and not vendor_id:
                    raise ValueError("contractor rows require vendor_id")
                line_id = (row.get("line_id") or "").strip() or None
                role = (row.get("role") or "").strip()
                department = (row.get("department") or "").strip()
                if not role or len(role) > 64 or not department or len(department) > 64:
                    raise ValueError("role and department must contain 1-64 characters")
                ot_hours = float(row.get("ot_week_hours") or "")
                shift_end_text = (row.get("last_shift_end_utc") or "").strip()
                shift_end = datetime.fromisoformat(shift_end_text) if shift_end_text else None
                if shift_end is not None and (shift_end.tzinfo is None or shift_end > received):
                    raise ValueError("last_shift_end_utc must be a timezone-aware past timestamp")
                rest_as_of = timestamp(row, "rest_hours_as_of_utc")
                ot_as_of = timestamp(row, "ot_week_as_of_utc")
                capacity_as_of = timestamp(row, "recovery_capacity_as_of_utc")
                capacity_raw = (row.get("recovery_assignable_minutes") or "").strip()
                capacity = int(capacity_raw) if capacity_raw else None
                if (capacity is None) != (capacity_as_of is None) or (capacity is not None and not 0 <= capacity <= 1440):
                    raise ValueError("Recovery capacity requires paired assignable minutes (0–1440) and observation time")
                rest_hours = float(row.get("hours_since_last_shift") or "") if shift_end is None else (
                    (rest_as_of - shift_end).total_seconds() / 3600 if rest_as_of else -1
                )
                if rest_as_of is None or ot_as_of is None or not 0 <= ot_hours <= 168 or not 0 <= rest_hours <= 336:
                    raise ValueError("Rest and overtime values require bounded, timezone-aware observation times")
                skills = sorted({canonical_skill_code(s)[:64] for s in (row.get("skills") or "").split(";") if s.strip()})
                if len(skills) > 30:
                    raise ValueError("at most 30 skills are allowed per employee")
                cert_map = json.loads(row.get("certifications") or "{}")
                if not isinstance(cert_map, dict) or len(cert_map) > 30:
                    raise ValueError("certifications must be an object with up to 30 skill codes")
                certs = {canonical_skill_code(code): date.fromisoformat(expiry) for code, expiry in cert_map.items()}
                if any(not code or len(code) > 64 for code in certs):
                    raise ValueError("Certification skill codes must contain 1–64 characters")
                cert_until = (row.get("loto_valid_until") or "").strip()
                if cert_until:
                    certs["LOTO"] = date.fromisoformat(cert_until)
                if not (row.get("active") or "").strip() or not (row.get("weekly_off") or "").strip():
                    raise ValueError("active and weekly_off require explicit flags")
                rows.append({
                    "id": employee_id,
                    "role": role,
                    "department": department,
                    "shift_id": shift_id,
                    "line_id": line_id,
                    "employment_type": employment_type,
                    "vendor_id": vendor_id,
                    "is_active": parse_bool(row.get("active"), default=True),
                    "weekly_off": parse_bool(row.get("weekly_off"), default=False),
                    "ot_week_hours": ot_hours,
                    "hours_since_last_shift": rest_hours,
                    "skills": skills,
                    "certificates": certs,
                    "last_shift_end_utc": shift_end,
                    "rest_hours_as_of_utc": rest_as_of,
                    "ot_week_as_of_utc": ot_as_of,
                    "recovery_assignable_minutes": capacity,
                    "recovery_capacity_as_of_utc": capacity_as_of,
                })
                seen_ids.add(employee_id)
            except (ValueError, TypeError) as exc:
                errors.append({"row": row_number, "error": str(exc)[:180]})
    except csv.Error as exc:
        raise HTTPException(status_code=400, detail="Malformed CSV row.") from exc
    if errors:
        raise HTTPException(status_code=422, detail={"message": "Roster validation failed; no rows were imported.", "errors": errors[:50], "error_count": len(errors)})
    if not rows:
        raise HTTPException(status_code=422, detail="Roster CSV contains no employee rows.")

    shifts = {item.id for item in db.scalars(select(Shift).where(Shift.plant_id == plant_id)).all()}
    lines = {item.id for item in db.scalars(select(ProductionLine).where(ProductionLine.plant_id == plant_id)).all()}
    vendors = {item.id for item in db.scalars(select(Vendor).where(Vendor.plant_id == plant_id)).all()}
    existing = {item.id: item for item in db.scalars(select(Employee).where(Employee.id.in_([r["id"] for r in rows]))).all()}
    ref_errors = []
    for index, item in enumerate(rows, start=2):
        if item["shift_id"] not in shifts:
            ref_errors.append({"row": index, "error": "shift_id_not_in_plant"})
        if item["line_id"] and item["line_id"] not in lines:
            ref_errors.append({"row": index, "error": "line_id_not_in_plant"})
        if item["vendor_id"] and item["vendor_id"] not in vendors:
            ref_errors.append({"row": index, "error": "vendor_id_not_in_plant"})
        if item["id"] in existing and existing[item["id"]].plant_id != plant_id:
            ref_errors.append({"row": index, "error": "employee_id_belongs_to_another_plant"})
    if ref_errors:
        raise HTTPException(status_code=422, detail={"message": "Roster references failed validation; no rows were imported.", "errors": ref_errors[:50], "error_count": len(ref_errors)})

    inserted = updated = 0
    for item in rows:
        employee = existing.get(item["id"])
        if employee is None:
            employee = Employee(
                id=item["id"], plant_id=plant_id, name=item["id"],
                on_leave=False, absent=False, assigned_case_id=None,
            )
            db.add(employee)
            inserted += 1
        else:
            updated += 1
            if employee.is_synthetic:
                # Do not carry seeded absence state into the first live roster snapshot.
                employee.on_leave = False
                employee.absent = False
        for field in ("role", "department", "shift_id", "line_id", "employment_type", "vendor_id", "is_active", "weekly_off", "ot_week_hours", "hours_since_last_shift", "last_shift_end_utc", "rest_hours_as_of_utc", "ot_week_as_of_utc", "recovery_assignable_minutes", "recovery_capacity_as_of_utc"):
            setattr(employee, field, item[field])
        employee.is_synthetic = False
        db.flush()
        if "skills" in headers:
            db.query(EmployeeSkill).filter(EmployeeSkill.employee_id == employee.id).delete(synchronize_session=False)
            db.add_all([EmployeeSkill(employee_id=employee.id, skill_name=skill, level=1) for skill in item["skills"]])
        if "certifications" in headers or "loto_valid_until" in headers:
            existing_certs = db.scalars(select(Certification).where(Certification.employee_id == employee.id)).all()
            for cert in existing_certs:
                if "certifications" in headers or canonical_skill_code(cert.skill_code or cert.skill_name) == "LOTO":
                    db.delete(cert)
            for code, expiry in item["certificates"].items():
                db.add(Certification(
                    employee_id=employee.id, cert_name=code, skill_name=code, skill_code=code,
                    expires_on=expiry.isoformat(), expires_on_date=expiry, expired=False,
                ))

    digest = hashlib.sha256(raw).hexdigest()
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        actor_issuer=actor.issuer,
        actor_subject=actor.subject,
        kind="workforce_roster_import",
        message=f"Imported {len(rows)} workforce roster rows from {source_system}; inserted {inserted}, updated {updated}.",
        details={"source_system": source_system, "row_count": len(rows), "inserted": inserted, "updated": updated, "sha256": digest, "missing_employees_deactivated": False},
    )
    live_bus.emit_durable(
        db,
        event_type="workforce_roster_updated",
        data={"plant_id": plant_id, "source_system": source_system, "row_count": len(rows), "inserted": inserted, "updated": updated},
        plant_id=plant_id,
    )
    db.commit()
    return {
        "plant_id": plant_id,
        "source_system": source_system,
        "rows_imported": len(rows),
        "inserted": inserted,
        "updated": updated,
        "missing_employees_deactivated": False,
        "personal_names_and_demographics_imported": False,
        "sha256": digest,
    }


@router.post("/integrations/imports/workforce-vendors-csv")
async def import_workforce_vendors_csv(
    request: Request,
    source_system: str = Query(default="vms_csv", min_length=1, max_length=48, pattern=r"^[A-Za-z0-9_.-]+$"),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    """Upsert VMS vendor capacity and queue durable reassessment jobs for changed capacity."""
    plant = get_plant(db, plant_id)
    if actor.auth_mode != "oidc" or plant.is_synthetic:
        raise HTTPException(status_code=403, detail="VMS vendor imports require OIDC and a non-synthetic plant.")
    if actor.role not in {"Workforce Coordinator", "Plant Manager"}:
        raise HTTPException(status_code=403, detail="Workforce Coordinator or Plant Manager role required.")
    raw = await request.body()
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Vendor CSV must be between 1 byte and 2 MiB.")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        headers = [str(header or "").strip() for header in (reader.fieldnames or [])]
        reader.fieldnames = headers
    except (UnicodeDecodeError, csv.Error) as exc:
        raise HTTPException(status_code=400, detail="Vendor CSV must be valid UTF-8 CSV.") from exc
    required = {"vendor_id", "vendor_code", "name", "specialty", "contract_headcount_cap", "hourly_rate", "sla_response_hours"}
    optional = {"active"}
    if len(headers) != len(set(headers)) or not required.issubset(headers) or set(headers) - required - optional:
        raise HTTPException(status_code=400, detail={"message": "CSV headers do not match the VMS vendor contract.", "required_headers": sorted(required), "optional_headers": sorted(optional)})

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_codes: set[str] = set()
    try:
        for row_number, row in enumerate(reader, start=2):
            if len(rows) >= 1000:
                raise HTTPException(status_code=413, detail="Vendor CSV is limited to 1,000 rows.")
            try:
                if None in row:
                    raise ValueError("too_many_columns")
                vendor_id = (row.get("vendor_id") or "").strip()
                vendor_code = (row.get("vendor_code") or "").strip()
                name = (row.get("name") or "").strip()
                specialty = (row.get("specialty") or "").strip()
                if not vendor_id or len(vendor_id) > 32 or not vendor_code or len(vendor_code) > 24:
                    raise ValueError("vendor_id or vendor_code is empty or too long")
                if not name or len(name) > 120 or not specialty or len(specialty) > 80:
                    raise ValueError("name or specialty is empty or too long")
                if vendor_id in seen_ids or vendor_code in seen_codes:
                    raise ValueError("duplicate vendor_id or vendor_code in upload")
                cap = int((row.get("contract_headcount_cap") or "").strip())
                hourly_rate = float((row.get("hourly_rate") or "").strip())
                sla_hours = float((row.get("sla_response_hours") or "").strip())
                if not 0 <= cap <= 500 or not 0 <= hourly_rate <= 100000 or not 0.1 <= sla_hours <= 720:
                    raise ValueError("capacity, hourly rate, or response SLA is outside allowed bounds")
                active_raw = (row.get("active") or "true").strip().lower()
                if active_raw not in {"true", "false", "1", "0", "yes", "no"}:
                    raise ValueError("active must be true or false")
                rows.append({
                    "id": vendor_id,
                    "vendor_code": vendor_code,
                    "name": name,
                    "specialty": specialty,
                    "contract_headcount_cap": cap,
                    "hourly_rate": hourly_rate,
                    "sla_response_hours": sla_hours,
                    "active": active_raw in {"true", "1", "yes"},
                })
                seen_ids.add(vendor_id)
                seen_codes.add(vendor_code)
            except (ValueError, TypeError) as exc:
                errors.append({"row": row_number, "error": str(exc)[:180]})
    except csv.Error as exc:
        raise HTTPException(status_code=400, detail="Malformed CSV row.") from exc
    if errors:
        raise HTTPException(status_code=422, detail={"message": "Vendor validation failed; no rows were imported.", "errors": errors[:50], "error_count": len(errors)})
    if not rows:
        raise HTTPException(status_code=422, detail="Vendor CSV contains no rows.")

    existing = {item.id: item for item in db.scalars(select(Vendor).where(Vendor.id.in_([row["id"] for row in rows]))).all()}
    code_owners = {item.vendor_code: item for item in db.scalars(select(Vendor).where(Vendor.vendor_code.in_([row["vendor_code"] for row in rows]))).all()}
    ref_errors = []
    for row_number, item in enumerate(rows, start=2):
        current = existing.get(item["id"])
        code_owner = code_owners.get(item["vendor_code"])
        if current and current.plant_id != plant_id:
            ref_errors.append({"row": row_number, "error": "vendor_id_belongs_to_another_plant"})
        if code_owner and (not current or code_owner.id != current.id):
            ref_errors.append({"row": row_number, "error": "vendor_code_already_owned"})
    if ref_errors:
        raise HTTPException(status_code=422, detail={"message": "Vendor references failed validation; no rows were imported.", "errors": ref_errors[:50], "error_count": len(ref_errors)})

    digest = hashlib.sha256(raw).hexdigest()
    now = utcnow()
    inserted = updated = 0
    changed_capacity: list[tuple[Vendor, int, bool]] = []
    for item in rows:
        vendor = existing.get(item["id"])
        old_capacity = vendor.contract_headcount_cap if vendor else None
        old_active = vendor.active if vendor else None
        if vendor is None:
            vendor = Vendor(id=item["id"], plant_id=plant_id, **{key: item[key] for key in ("vendor_code", "name", "specialty", "contract_headcount_cap", "hourly_rate", "sla_response_hours", "active")})
            db.add(vendor)
            inserted += 1
        else:
            updated += 1
            for key in ("vendor_code", "name", "specialty", "contract_headcount_cap", "hourly_rate", "sla_response_hours", "active"):
                setattr(vendor, key, item[key])
        vendor.is_synthetic = False
        vendor.capacity_observed_at_utc = now
        if old_capacity != vendor.contract_headcount_cap or old_active != vendor.active:
            changed_capacity.append((vendor, vendor.contract_headcount_cap, vendor.active))

    db.flush()
    queued_rechecks = 0
    for vendor, new_capacity, new_active_status in changed_capacity:
        change = WorkforceChangeEventRequest(
            event_type="vendor_capacity_change",
            idempotency_key=f"vms-{uuid.uuid4()}-{vendor.id}",
            source_system=source_system,
            source_id=source_system,
            event_ts_utc=now,
            vendor_id=vendor.id,
            new_contract_headcount_cap=new_capacity,
            new_active_status=new_active_status,
            reason="VMS vendor capacity snapshot changed.",
        )
        job, created, conflict = enqueue_event_job(
            db,
            plant_id=plant_id,
            source_domain="workforce",
            event_type="workforce_change",
            idempotency_key=change.idempotency_key,
            request_payload={"payload": change.model_dump(mode="json"), "default_now_utc": now.isoformat()},
            actor=actor,
            now_utc=now,
        )
        if conflict:
            raise HTTPException(status_code=409, detail=f"Conflicting VMS capacity recheck job for vendor '{vendor.id}'.")
        queued_rechecks += int(created)

    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="workforce_vendor_import",
        message=f"Imported {len(rows)} VMS vendor rows from {source_system}; inserted {inserted}, updated {updated}, queued {queued_rechecks} capacity rechecks.",
        details={"source_system": source_system, "row_count": len(rows), "inserted": inserted, "updated": updated, "queued_capacity_rechecks": queued_rechecks, "sha256": digest, "missing_vendors_deactivated": False},
        at_utc=now,
    )
    live_bus.emit_durable(
        db,
        event_type="workforce_vendor_capacity_updated",
        data={"plant_id": plant_id, "row_count": len(rows), "queued_capacity_rechecks": queued_rechecks},
        plant_id=plant_id,
    )
    db.commit()
    return {
        "plant_id": plant_id,
        "source_system": source_system,
        "rows_imported": len(rows),
        "inserted": inserted,
        "updated": updated,
        "queued_capacity_rechecks": queued_rechecks,
        "missing_vendors_deactivated": False,
        "sha256": digest,
    }


@router.get("/integrations/cmms/work-requests")
def list_cmms_work_request_receipts(
    status: str | None = Query(default=None, pattern=r"^(prepared|queued|sending|accepted|rejected|failed|unknown)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    filters = [CmmsWorkRequestDraft.plant_id == plant_id]
    if status:
        filters.append(CmmsWorkRequestDraft.status == status)
    total = db.scalar(select(func.count(CmmsWorkRequestDraft.id)).where(*filters)) or 0
    drafts = db.scalars(
        select(CmmsWorkRequestDraft)
        .where(*filters)
        .order_by(desc(CmmsWorkRequestDraft.created_at_utc))
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    action_ids = [draft.work_action_id for draft in drafts]
    actions = {
        action.id: action
        for action in db.scalars(select(WorkAction).where(WorkAction.id.in_(action_ids or ["__none__"]))).all()
    }
    case_ids = list({draft.case_id for draft in drafts})
    cases = {
        case.id: case
        for case in db.scalars(select(IncidentCase).where(IncidentCase.id.in_(case_ids or ["__none__"]))).all()
    }
    return {
        "plant_id": plant_id,
        "page": page,
        "page_size": page_size,
        "total": total,
        "automatic_retries": False,
        "receipts": [
            {
                "draft_id": draft.id,
                "case_code": cases[draft.case_id].case_code if draft.case_id in cases else None,
                "work_action_id": draft.work_action_id,
                "work_request_code": actions[draft.work_action_id].action_code if draft.work_action_id in actions else None,
                "status": draft.status,
                "response_code": draft.response_code,
                "error_category": draft.error_category,
                "attempt_count": draft.attempt_count,
                "submitted_by_role": draft.submitted_by_role,
                "submission_requested_at_utc": draft.submission_requested_at_utc.isoformat() if draft.submission_requested_at_utc else None,
                "attempted_at_utc": draft.attempted_at_utc.isoformat() if draft.attempted_at_utc else None,
                "accepted_at_utc": draft.accepted_at_utc.isoformat() if draft.accepted_at_utc else None,
            }
            for draft in drafts
        ],
    }


@router.get("/integrations/cmms")
def get_cmms_route(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    route = db.get(PlantCmmsRoute, plant_id)
    plant = get_plant(db, plant_id)
    return {
        "plant_id": plant_id,
        "plant_is_synthetic": plant.is_synthetic,
        "endpoint_url": route.endpoint_url if route else None,
        "bearer_token_env_var": route.bearer_token_env_var if route else None,
        "secret_configured_on_api": bool(route and os.environ.get(route.bearer_token_env_var)),
        "enabled": bool(route and route.enabled),
        "external_submission_enabled": get_settings().enable_external_cmms,
        "explicit_action_request_required": True,
        "synthetic_action_submission_allowed": False,
        "automatic_retries": False,
    }


@router.put("/integrations/cmms")
def upsert_cmms_route(
    body: CmmsRouteUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    get_plant(db, plant_id)
    settings = get_settings()
    parsed = urlparse(body.endpoint_url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query:
        raise HTTPException(status_code=400, detail="CMMS endpoint must be HTTPS and contain no embedded credentials, query, or fragment.")
    host = parsed.hostname.lower()
    if body.enabled and not settings.enable_external_cmms:
        raise HTTPException(status_code=503, detail="Set ENABLE_EXTERNAL_CMMS=true on the worker before enabling CMMS submission.")
    if body.enabled and not os.environ.get(body.bearer_token_env_var, "").strip():
        raise HTTPException(status_code=400, detail=f"Bearer token environment variable '{body.bearer_token_env_var}' is not configured.")
    if body.enabled and not settings.cmms_allowed_hosts_list:
        raise HTTPException(status_code=503, detail="CMMS_ALLOWED_HOSTS must be configured before enabling CMMS submission.")
    if body.enabled and host not in settings.cmms_allowed_hosts_list:
        raise HTTPException(status_code=403, detail="CMMS endpoint host is not in CMMS_ALLOWED_HOSTS.")

    route = db.get(PlantCmmsRoute, plant_id)
    if route is None:
        route = PlantCmmsRoute(
            plant_id=plant_id,
            endpoint_url=body.endpoint_url.strip(),
            bearer_token_env_var=body.bearer_token_env_var,
            enabled=body.enabled,
            updated_by_role=actor.role,
            updated_by_name=actor.actor_name,
            updated_at_utc=utcnow(),
        )
        db.add(route)
    else:
        route.endpoint_url = body.endpoint_url.strip()
        route.bearer_token_env_var = body.bearer_token_env_var
        route.enabled = body.enabled
        route.updated_by_role = actor.role
        route.updated_by_name = actor.actor_name
        route.updated_at_utc = utcnow()
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="cmms_route_config",
        message=f"{'Enabled' if body.enabled else 'Disabled'} generic CMMS route: {body.change_reason}",
        details={"endpoint_host": host, "bearer_token_env_var": body.bearer_token_env_var},
    )
    db.commit()
    return {
        "plant_id": plant_id,
        "endpoint_host": host,
        "bearer_token_env_var": route.bearer_token_env_var,
        "enabled": route.enabled,
        "secret_value_stored": False,
        "automatic_retries": False,
    }


@router.get("/integrations/notifications/teams")
def get_teams_notification_route(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    route = db.get(PlantNotificationRoute, plant_id)
    return {
        "plant_id": plant_id,
        "provider": route.provider if route else "teams",
        "enabled": bool(route and route.enabled),
        "webhook_env_var": route.webhook_env_var if route else None,
        "secret_configured_on_api": bool(route and os.environ.get(route.webhook_env_var)),
        "external_delivery_enabled": get_settings().enable_external_notifications,
        "delivery_ack_is_separate": True,
    }


@router.put("/integrations/notifications/teams")
def upsert_teams_notification_route(
    body: TeamsNotificationRouteUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    get_plant(db, plant_id)
    settings = get_settings()
    webhook = os.environ.get(body.webhook_env_var, "").strip()
    if body.enabled and not settings.enable_external_notifications:
        raise HTTPException(status_code=503, detail="Set ENABLE_EXTERNAL_NOTIFICATIONS=true on the worker before enabling Teams delivery.")
    if body.enabled and not webhook:
        raise HTTPException(status_code=400, detail=f"Webhook secret environment variable '{body.webhook_env_var}' is not configured.")
    if body.enabled and settings.app_env == "production" and not settings.notification_allowed_hosts_list:
        raise HTTPException(status_code=503, detail="NOTIFICATION_ALLOWED_HOSTS must be configured before enabling production delivery.")
    parsed = urlparse(webhook) if webhook else None
    if body.enabled and (not parsed or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password):
        raise HTTPException(status_code=400, detail="Teams webhook must be an HTTPS URL without embedded credentials.")
    if body.enabled and settings.notification_allowed_hosts_list and parsed and parsed.hostname and parsed.hostname.lower() not in settings.notification_allowed_hosts_list:
        raise HTTPException(status_code=403, detail="Teams webhook host is not in NOTIFICATION_ALLOWED_HOSTS.")

    route = db.get(PlantNotificationRoute, plant_id)
    if route is None:
        route = PlantNotificationRoute(
            plant_id=plant_id,
            provider="teams",
            webhook_env_var=body.webhook_env_var,
            enabled=body.enabled,
            updated_by_role=actor.role,
            updated_by_name=actor.actor_name,
            updated_at_utc=utcnow(),
        )
        db.add(route)
    else:
        route.webhook_env_var = body.webhook_env_var
        route.enabled = body.enabled
        route.updated_by_role = actor.role
        route.updated_by_name = actor.actor_name
        route.updated_at_utc = utcnow()
    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="notification_route_config",
        message=f"{'Enabled' if body.enabled else 'Disabled'} Teams notification delivery: {body.change_reason}",
        details={"provider": "teams", "webhook_env_var": body.webhook_env_var},
    )
    db.commit()
    return {
        "plant_id": plant_id,
        "provider": "teams",
        "enabled": route.enabled,
        "webhook_env_var": route.webhook_env_var,
        "secret_value_stored": False,
        "delivery_ack_is_separate": True,
    }


def _serialize_connector(connector: PlantConnector, timezone: str) -> dict[str, Any]:
    return {
        "id": connector.id,
        "plant_id": connector.plant_id,
        "name": connector.name,
        "connector_type": connector.connector_type,
        "endpoint_url": connector.endpoint_url,
        "enabled": connector.enabled,
        "poll_interval_seconds": connector.poll_interval_seconds,
        "timeout_seconds": connector.timeout_seconds,
        "security_policy": connector.security_policy,
        "security_mode": connector.security_mode,
        "username_env_var": connector.username_env_var,
        "password_env_var": connector.password_env_var,
        "client_certificate_env_var": connector.client_certificate_env_var,
        "private_key_env_var": connector.private_key_env_var,
        "server_certificate_env_var": connector.server_certificate_env_var,
        "health_status": connector.health_status,
        "last_error_category": connector.last_error_category,
        "last_attempt_local": to_plant_local_iso(connector.last_attempt_at_utc, timezone),
        "last_success_local": to_plant_local_iso(connector.last_success_at_utc, timezone),
        "next_poll_local": to_plant_local_iso(connector.next_poll_at_utc, timezone),
        "updated_by_role": connector.updated_by_role,
        "updated_by_name": connector.updated_by_name,
        "updated_at_local": to_plant_local_iso(connector.updated_at_utc, timezone),
    }


@router.get("/integrations/connectors")
def list_connectors(
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    _actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    plant = get_plant(db, plant_id)
    connectors = db.scalars(
        select(PlantConnector)
        .where(PlantConnector.plant_id == plant_id)
        .order_by(PlantConnector.name, PlantConnector.id)
    ).all()
    mappings = db.scalars(
        select(TagMapping)
        .where(TagMapping.plant_id == plant_id, TagMapping.connector_id.is_not(None))
        .order_by(TagMapping.id)
    ).all()
    mapped_by_connector: dict[str, list[dict[str, str]]] = {}
    for mapping in mappings:
        mapped_by_connector.setdefault(mapping.connector_id or "", []).append(
            {"sensor_id": mapping.id, "node_id": mapping.source_address, "metric_key": mapping.metric_key}
        )
    return {
        "plant_id": plant_id,
        "is_synthetic_plant": plant.is_synthetic,
        "connectors": [
            {**_serialize_connector(connector, plant.timezone), "tag_mappings": mapped_by_connector.get(connector.id, [])}
            for connector in connectors
        ],
        "synthetic_development_default": not connectors,
    }


@router.put("/integrations/connectors/opcua")
def upsert_opcua_connector(
    body: OpcUaConnectorUpdateRequest,
    plant_id: str = Depends(resolve_plant_id),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(resolve_actor),
) -> dict[str, Any]:
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    plant = get_plant(db, plant_id)
    settings = get_settings()
    if settings.app_env == "production" and body.enabled and body.security_mode != "SignAndEncrypt":
        raise HTTPException(status_code=400, detail="Production OPC UA connectors must use SignAndEncrypt.")
    endpoint_host = (urlparse(body.endpoint_url).hostname or "").lower()
    allowed_hosts = settings.opcua_allowed_hosts_list
    if settings.app_env == "production" and body.enabled and not allowed_hosts:
        raise HTTPException(status_code=503, detail="OPCUA_ALLOWED_HOSTS must be configured before enabling production OT connectors.")
    if body.enabled and allowed_hosts and endpoint_host not in allowed_hosts:
        raise HTTPException(status_code=403, detail="OPC UA endpoint host is not in OPCUA_ALLOWED_HOSTS.")

    tags: list[TagMapping] = []
    for mapping in body.tag_mappings:
        tag = db.get(TagMapping, mapping.sensor_id)
        if not tag or tag.plant_id != plant_id:
            raise HTTPException(status_code=400, detail=f"Sensor '{mapping.sensor_id}' is not configured for plant '{plant_id}'.")
        tags.append(tag)

    connector = db.scalar(
        select(PlantConnector).where(PlantConnector.plant_id == plant_id, PlantConnector.name == body.name)
    )
    if connector is None:
        connector = PlantConnector(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            name=body.name,
            connector_type="opcua",
            endpoint_url=body.endpoint_url,
            updated_by_role=actor.role,
            updated_by_name=actor.actor_name,
            updated_at_utc=utcnow(),
        )
        db.add(connector)

    for tag in tags:
        if tag.connector_id and tag.connector_id != connector.id:
            raise HTTPException(status_code=409, detail=f"Sensor '{tag.id}' is already assigned to another connector.")

    selected_sensor_ids = {tag.id for tag in tags}
    removed_tags = db.scalars(
        select(TagMapping).where(TagMapping.connector_id == connector.id, TagMapping.plant_id == plant_id)
    ).all()
    for tag in removed_tags:
        if tag.id not in selected_sensor_ids:
            tag.connector_id = None
            tag.source_protocol = "OPC_UA_SIM"

    connector.connector_type = "opcua"
    connector.endpoint_url = body.endpoint_url
    connector.enabled = body.enabled
    connector.poll_interval_seconds = body.poll_interval_seconds
    connector.timeout_seconds = body.timeout_seconds
    connector.security_policy = body.security_policy
    connector.security_mode = body.security_mode
    connector.username_env_var = body.username_env_var
    connector.password_env_var = body.password_env_var
    connector.client_certificate_env_var = body.client_certificate_env_var
    connector.private_key_env_var = body.private_key_env_var
    connector.server_certificate_env_var = body.server_certificate_env_var
    connector.next_poll_at_utc = utcnow() if body.enabled else None
    connector.health_status = "queued" if body.enabled else "disabled"
    connector.last_error_category = None
    connector.updated_by_role = actor.role
    connector.updated_by_name = actor.actor_name
    connector.updated_at_utc = utcnow()

    plant.config_version += 1
    for tag, mapping in zip(tags, body.tag_mappings, strict=True):
        tag.source_protocol = "OPC_UA_LIVE"
        tag.source_address = mapping.node_id
        tag.connector_id = connector.id
        tag.config_version = plant.config_version

    log_audit(
        db,
        plant_id=plant_id,
        actor_role=actor.role,
        actor_name=actor.actor_name,
        kind="connector_config",
        message=(
            f"{'Enabled' if body.enabled else 'Disabled'} read-only OPC UA connector '{body.name}' "
            f"with {len(tags)} mapped tag(s): {body.change_reason}"
        ),
        details={
            "connector_id": connector.id,
            "connector_type": "opcua",
            "mapped_sensor_ids": [tag.id for tag in tags],
            "config_version": plant.config_version,
        },
    )
    db.commit()
    db.refresh(connector)
    return {
        **_serialize_connector(connector, plant.timezone),
        "tag_mappings": [
            {"sensor_id": tag.id, "node_id": tag.source_address, "metric_key": tag.metric_key}
            for tag in tags
        ],
        "advisory_only": True,
        "plc_writes_enabled": False,
    }
