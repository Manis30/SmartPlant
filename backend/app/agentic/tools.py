"""Read-only, plant-scoped, Pydantic-validated Investigator tools with strict bounds and auditing."""
from __future__ import annotations

import hashlib
import time
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, or_, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, utcnow
from app.models import (
    AgentFinding,
    ApprovalRecord,
    AssetDependency,
    AuditEvent,
    Certification,
    Employee,
    EvidenceRef,
    IncidentCase,
    MaintenanceHistorySeed,
    MeterBoundary,
    PermitToWorkStatus,
    ProductionLine,
    ProductionOrder,
    TagMapping,
    TariffSchedule,
    TelemetryReading,
    UtilityAsset,
    VerificationRecord,
    WorkAction,
)
from app.services.knowledge_retrieval import find_relevant_plant_documents, search_knowledge_chunks

_MAX_RESULT_ROWS = 24


class CrossPlantToolAccessError(PermissionError):
    """Raised when a tool call targets a plant or record outside the active tenant/plant scope."""


class BoundedToolBudgetError(RuntimeError):
    """Raised when an investigation exceeds max tool calls or wall-clock budget."""


class ToolCallContext:
    def __init__(
        self,
        db: Session,
        *,
        plant_id: str,
        case_id: str | None = None,
        max_calls: int = 8,
        max_seconds: float = 60.0,
    ) -> None:
        self.db = db
        self.plant_id = plant_id
        self.case_id = case_id
        self.max_calls = max_calls
        self.max_seconds = max_seconds
        self.started_monotonic = time.monotonic()
        self.calls_made = 0
        self.audit_entries: list[str] = []

    def assert_within_budget(self) -> None:
        if self.calls_made >= self.max_calls:
            raise BoundedToolBudgetError(f"Investigation tool call cap ({self.max_calls}) reached.")
        if (time.monotonic() - self.started_monotonic) > self.max_seconds:
            raise BoundedToolBudgetError(f"Investigation wall-clock cap ({self.max_seconds}s) reached.")

    def check_plant(self, requested_plant_id: str | None) -> str:
        target = (requested_plant_id or self.plant_id).strip()
        if target != self.plant_id:
            self._audit("tool_cross_plant_denied", f"Rejected cross-plant tool request for '{target}'.", {"target": target})
            raise CrossPlantToolAccessError(f"Tool request plant '{target}' violates active scope '{self.plant_id}'.")
        return target

    def record_call(self, tool_name: str, details: dict[str, Any]) -> None:
        self.calls_made += 1
        self._audit(f"investigator_tool:{tool_name}", f"Read-only tool {tool_name} executed.", details)

    def _audit(self, kind: str, message: str, details: dict[str, Any]) -> None:
        self.audit_entries.append(kind)
        payload = {"plant_id": self.plant_id, "case_id": self.case_id, "kind": kind, **details}
        ev_hash = hashlib.sha256(f"{utcnow().isoformat()}:{kind}:{len(self.audit_entries)}:{payload}".encode("utf-8")).hexdigest()
        self.db.add(
            AuditEvent(
                plant_id=self.plant_id,
                case_id=self.case_id,
                actor_role="Investigator",
                actor_name="Bounded Investigator Tool",
                kind=kind[:48],
                message=message,
                details={**details, "read_only": True},
                created_at_utc=utcnow(),
                event_hash=ev_hash,
            )
        )


class GetCaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    case_id: str = Field(..., min_length=1, max_length=64)


class QueryTelemetryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    asset_id: str = Field(..., min_length=1, max_length=32)
    metric: str | None = Field(default=None, max_length=48)
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    agg: Literal["latest", "min", "max", "avg", "series"] = "series"


class AssetContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    asset_id: str = Field(..., min_length=1, max_length=32)


class MaintenanceHistoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    asset_id: str = Field(..., min_length=1, max_length=32)
    limit: int = Field(default=10, ge=1, le=_MAX_RESULT_ROWS)


class ProductionContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    line_id: str = Field(..., min_length=1, max_length=32)


class TariffWindowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    start_hour: int = Field(default=0, ge=0, le=23)
    end_hour: int = Field(default=24, ge=1, le=24)


class RosterCoverageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    line_id: str | None = Field(default=None, max_length=32)
    shift_id: str | None = Field(default=None, max_length=16)


class PermitsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    zone_id: str = Field(..., min_length=1, max_length=32)
    active_only: bool = True


class CertificationsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    skill: str = Field(..., min_length=1, max_length=64)


class SearchKnowledgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    query: str = Field(..., min_length=1, max_length=240)
    doc_types: list[str] = Field(default_factory=list, max_length=6)
    k: int = Field(default=5, ge=1, le=10)


class SimilarCasesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    case_id: str = Field(..., min_length=1, max_length=64)
    k: int = Field(default=3, ge=1, le=10)


class RunWhatIfInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plant_id: str | None = None
    case_id: str = Field(..., min_length=1, max_length=64)
    option_kind: Literal["load_shift", "shift_cover", "maintenance_window"]
    parameters: dict[str, Any] = Field(default_factory=dict)


def get_case_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = GetCaseInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    case = ctx.db.scalar(select(IncidentCase).where(IncidentCase.id == args.case_id, IncidentCase.plant_id == pid))
    if case is None:
        raise CrossPlantToolAccessError("Case not found within active plant scope.")
    findings = ctx.db.scalars(
        select(AgentFinding).where(AgentFinding.case_id == case.id).order_by(AgentFinding.created_at_utc.desc()).limit(_MAX_RESULT_ROWS)
    ).all()
    ev_rows = ctx.db.scalars(
        select(EvidenceRef).where(EvidenceRef.case_id == case.id, EvidenceRef.is_synthetic.is_(case.is_synthetic)).limit(_MAX_RESULT_ROWS)
    ).all()
    ctx.record_call("get_case", {"case_id": case.id})
    return {
        "case_id": case.id,
        "case_code": case.case_code,
        "status": case.status,
        "primary_domain": case.primary_domain,
        "affected_assets": list(case.affected_assets or []),
        "affected_lines": list(case.affected_lines or []),
        "evidence_ids": [e.evidence_code for e in ev_rows],
        "findings": [
            {"id": f.id, "domain": f.domain, "finding_type": f.finding_type, "summary": f.summary}
            for f in findings
        ],
    }


def query_telemetry_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = QueryTelemetryInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    tag_filters = [TagMapping.plant_id == pid, TagMapping.asset_id == args.asset_id]
    if args.metric:
        tag_filters.append(TagMapping.metric_key == args.metric)
    tags = ctx.db.scalars(select(TagMapping).where(*tag_filters).limit(_MAX_RESULT_ROWS)).all()
    tag_ids = [t.id for t in tags]
    readings: list[TelemetryReading] = []
    if tag_ids:
        r_filters = [TelemetryReading.plant_id == pid, TelemetryReading.sensor_id.in_(tag_ids)]
        if args.start_utc:
            r_filters.append(TelemetryReading.ts_utc >= ensure_utc(args.start_utc))
        if args.end_utc:
            r_filters.append(TelemetryReading.ts_utc <= ensure_utc(args.end_utc))
        readings = list(
            ctx.db.scalars(select(TelemetryReading).where(*r_filters).order_by(desc(TelemetryReading.ts_utc)).limit(_MAX_RESULT_ROWS)).all()
        )
    vals = [float(r.value) for r in readings if r.value is not None and r.quality_flag == "good"]
    summary = {
        "count": len(readings),
        "good_count": len(vals),
        "latest": vals[0] if vals else None,
        "min": min(vals) if vals else None,
        "max": max(vals) if vals else None,
        "avg": round(sum(vals) / len(vals), 4) if vals else None,
    }
    ctx.record_call("query_telemetry", {"asset_id": args.asset_id, "metric": args.metric, "count": len(readings)})
    return {
        "asset_id": args.asset_id,
        "agg": args.agg,
        "summary": summary,
        "observations": [
            {
                "id": r.id,
                "sensor_id": r.sensor_id,
                "value": r.value,
                "unit": r.unit,
                "quality_flag": r.quality_flag,
                "ts_utc": ensure_utc(r.ts_utc).isoformat(),
            }
            for r in readings[:_MAX_RESULT_ROWS]
        ],
    }


def get_asset_context_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = AssetContextInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    asset = ctx.db.scalar(select(UtilityAsset).where(UtilityAsset.plant_id == pid, UtilityAsset.id == args.asset_id))
    deps = ctx.db.scalars(
        select(AssetDependency).where(AssetDependency.plant_id == pid, AssetDependency.upstream_asset_id == args.asset_id).limit(_MAX_RESULT_ROWS)
    ).all()
    meters = ctx.db.scalars(
        select(MeterBoundary).where(MeterBoundary.plant_id == pid, MeterBoundary.asset_id == args.asset_id).limit(_MAX_RESULT_ROWS)
    ).all()
    ctx.record_call("get_asset_context", {"asset_id": args.asset_id})
    return {
        "asset": {"id": asset.id, "name": asset.name, "asset_type": asset.asset_type} if asset else None,
        "dependencies": [
            {
                "downstream_asset_id": d.downstream_asset_id,
                "downstream_line_id": d.downstream_line_id,
                "dependency_type": d.dependency_type,
            }
            for d in deps
        ],
        "meter_boundaries": [{"meter_code": m.meter_code, "line_id": m.line_id, "supports_idle_calc": m.supports_idle_calc} for m in meters],
    }


def get_maintenance_history_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = MaintenanceHistoryInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    asset = ctx.db.scalar(select(UtilityAsset).where(UtilityAsset.plant_id == pid, UtilityAsset.id == args.asset_id))
    rows = (
        ctx.db.scalars(
            select(MaintenanceHistorySeed)
            .where(MaintenanceHistorySeed.asset_id == args.asset_id)
            .order_by(MaintenanceHistorySeed.days_ago)
            .limit(args.limit)
        ).all()
        if asset
        else []
    )
    ctx.record_call("get_maintenance_history", {"asset_id": args.asset_id, "count": len(rows)})
    return {
        "asset_id": args.asset_id,
        "records": [
            {"id": h.id, "days_ago": h.days_ago, "fault_type": h.fault_type, "downtime_min": h.downtime_min}
            for h in rows
        ],
    }


def get_production_context_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = ProductionContextInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    line = ctx.db.scalar(select(ProductionLine).where(ProductionLine.plant_id == pid, ProductionLine.id == args.line_id))
    orders = ctx.db.scalars(
        select(ProductionOrder).where(ProductionOrder.plant_id == pid, ProductionOrder.line_id == args.line_id).limit(_MAX_RESULT_ROWS)
    ).all()
    ctx.record_call("get_production_context", {"line_id": args.line_id})
    return {
        "line": {"id": line.id, "status": line.status, "unit_name": line.unit_name} if line else None,
        "orders": [
            {
                "id": o.id,
                "order_code": o.order_code,
                "urgency_tier": o.urgency_tier,
                "due_utc": o.due_utc.isoformat() if o.due_utc else None,
                "target_qty": o.target_qty,
                "status": o.status,
            }
            for o in orders
        ],
    }


def get_tariff_window_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = TariffWindowInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    rows = ctx.db.scalars(select(TariffSchedule).where(TariffSchedule.plant_id == pid).limit(_MAX_RESULT_ROWS)).all()
    ctx.record_call("get_tariff_window", {"count": len(rows)})
    return {
        "tariffs": [
            {"id": r.id, "band": r.name, "from_hour": r.from_hour, "to_hour": r.to_hour, "rate_per_kwh": r.rate_per_kwh}
            for r in rows
        ]
    }


def get_roster_coverage_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = RosterCoverageInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    filters = [Employee.plant_id == pid, Employee.is_active.is_(True)]
    if args.line_id:
        filters.append(Employee.line_id == args.line_id)
    if args.shift_id:
        filters.append(Employee.shift_id == args.shift_id)
    emps = ctx.db.scalars(select(Employee).where(*filters).limit(_MAX_RESULT_ROWS)).all()
    ctx.record_call("get_roster_coverage", {"count": len(emps)})
    return {
        "employees": [
            {
                "person_id": e.id,
                "shift_id": e.shift_id,
                "line_id": e.line_id,
                "absent": e.absent,
                "on_leave": e.on_leave,
                "weekly_off": e.weekly_off,
            }
            for e in emps
        ],
        "pseudonymous": True,
    }


def get_permits_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = PermitsInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    filters = [PermitToWorkStatus.plant_id == pid, PermitToWorkStatus.zone_id == args.zone_id]
    if args.active_only:
        filters.append(PermitToWorkStatus.status.in_(("active", "approved", "valid")))
    rows = ctx.db.scalars(select(PermitToWorkStatus).where(*filters).limit(_MAX_RESULT_ROWS)).all()
    ctx.record_call("get_permits", {"zone_id": args.zone_id, "count": len(rows)})
    return {
        "permits": [
            {
                "id": p.id,
                "status": p.status,
                "loto_state": p.loto_state,
                "expires_at_utc": ensure_utc(p.expires_at_utc).isoformat() if p.expires_at_utc else None,
            }
            for p in rows
        ]
    }


def get_certifications_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = CertificationsInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    rows = ctx.db.execute(
        select(Certification.employee_id, Certification.skill_name, Certification.expires_on)
        .join(Employee, Employee.id == Certification.employee_id)
        .where(Employee.plant_id == pid, or_(Certification.skill_code == args.skill, Certification.skill_name == args.skill))
        .limit(_MAX_RESULT_ROWS)
    ).all()
    ctx.record_call("get_certifications", {"skill": args.skill, "count": len(rows)})
    return {
        "holders": [{"person_id": emp_id, "skill": skill, "expires_on": exp} for emp_id, skill, exp in rows],
        "pseudonymous": True,
    }


def search_knowledge_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = SearchKnowledgeInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    hits = search_knowledge_chunks(
        ctx.db,
        plant_id=pid,
        query=args.query,
        doc_types=args.doc_types or None,
        limit=args.k,
    )
    if not hits and ctx.case_id:
        case = ctx.db.scalar(select(IncidentCase).where(IncidentCase.id == ctx.case_id, IncidentCase.plant_id == pid))
        if case:
            hits = find_relevant_plant_documents(ctx.db, case, now_utc=utcnow(), limit=args.k)
    ctx.record_call("search_knowledge", {"hits": len(hits)})
    return {"passages": hits, "untrusted_data": True}


def list_similar_cases_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = SimilarCasesInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    target = ctx.db.scalar(select(IncidentCase).where(IncidentCase.id == args.case_id, IncidentCase.plant_id == pid))
    if not target:
        raise CrossPlantToolAccessError("Target case outside plant scope.")
    rows = ctx.db.scalars(
        select(IncidentCase)
        .where(
            IncidentCase.plant_id == pid,
            IncidentCase.id != target.id,
            IncidentCase.is_synthetic.is_(target.is_synthetic),
            IncidentCase.primary_domain == target.primary_domain,
            IncidentCase.status == "Closed",
        )
        .order_by(desc(IncidentCase.closed_at_utc))
        .limit(args.k)
    ).all()
    memories: list[dict[str, Any]] = []
    for c in rows:
        acts = ctx.db.scalars(select(WorkAction).where(WorkAction.case_id == c.id).limit(12)).all()
        rejs = ctx.db.scalars(
            select(ApprovalRecord).where(ApprovalRecord.case_id == c.id, ApprovalRecord.status == "Rejected").limit(12)
        ).all()
        vers = ctx.db.scalars(select(VerificationRecord).where(VerificationRecord.case_id == c.id).limit(12)).all()
        memories.append({
            "id": c.id,
            "case_code": c.case_code,
            "title": c.title,
            "cause": c.cause,
            "affected_assets": list(c.affected_assets or []),
            "proposed_plans_count": len(c.options_compared or []),
            "approved_actions": [a.action_kind for a in acts if a.status in {"Completed", "Assigned", "In Progress"}],
            "failed_actions": [a.action_kind for a in acts if a.status == "Failed"],
            "rejected_approvals_count": len(rejs),
            "verified_outcomes": [{"domain": v.domain, "status": v.status} for v in vers],
            "advisory_only": True,
        })
    ctx.record_call("list_similar_cases", {"count": len(rows)})
    return {
        "similar_cases": memories,
        "historical_policy_note": "Historical case outcomes inform investigation only and never override current safety or eligibility constraints.",
    }


def run_whatif_tool(ctx: ToolCallContext, raw: dict[str, Any]) -> dict[str, Any]:
    ctx.assert_within_budget()
    args = RunWhatIfInput.model_validate(raw)
    pid = ctx.check_plant(args.plant_id)
    ctx.record_call("run_whatif", {"option_kind": args.option_kind, "case_id": args.case_id})
    return {
        "plant_id": pid,
        "case_id": args.case_id,
        "option_kind": args.option_kind,
        "advisory_only": True,
        "status": "delegated_to_solver_endpoint",
    }


INVESTIGATOR_TOOLS = {
    "get_case": get_case_tool,
    "query_telemetry": query_telemetry_tool,
    "get_asset_context": get_asset_context_tool,
    "get_maintenance_history": get_maintenance_history_tool,
    "get_production_context": get_production_context_tool,
    "get_tariff_window": get_tariff_window_tool,
    "get_roster_coverage": get_roster_coverage_tool,
    "get_permits": get_permits_tool,
    "get_certifications": get_certifications_tool,
    "search_knowledge": search_knowledge_tool,
    "list_similar_cases": list_similar_cases_tool,
    "run_whatif": run_whatif_tool,
}
