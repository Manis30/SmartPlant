"""Compliance packs and rule reviewer workflow (never invents legal parameters)."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import ActorContext, assert_can_edit_config
from app.core.time_utils import ensure_utc, utcnow
from app.knowledge.packs import PACK_SKELETONS
from app.models import AuditEvent, ComplianceRule
from app.services.config_service import get_plant
from app.services.knowledge_retrieval import ingest_knowledge_document

SUPPORT_NOT_CERTIFY_NOTICE = (
    "SmartPlant supports collection of compliance evidence and decision support; it does not certify regulatory compliance."
)


def install_compliance_pack(
    db: Session,
    *,
    plant_id: str,
    pack: str,
    actor: ActorContext,
) -> list[ComplianceRule]:
    """Install draft rule skeletons with NULL parameters and placeholder source_ref until site review."""
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    pack_key = pack.strip().lower()
    if pack_key not in PACK_SKELETONS:
        raise ValueError(f"Unsupported compliance pack '{pack}'.")
    plant = get_plant(db, plant_id)
    now = utcnow()
    created: list[ComplianceRule] = []
    for template in PACK_SKELETONS[pack_key]:
        code = str(template["rule_code"])
        existing = db.scalar(
            select(ComplianceRule).where(ComplianceRule.plant_id == plant_id, ComplianceRule.rule_code == code)
        )
        if existing is not None:
            created.append(existing)
            continue
        rule = ComplianceRule(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            rule_code=code,
            pack=pack_key,
            category=str(template["category"]),
            scope=str(template["scope"]),
            title=str(template["title"]),
            parameters=None,
            source_ref=None,
            status="draft",
            is_synthetic=plant.is_synthetic,
            created_at_utc=now,
            updated_at_utc=now,
        )
        db.add(rule)
        created.append(rule)
    db.flush()
    _audit_rule_change(
        db,
        plant_id=plant_id,
        actor=actor,
        kind="compliance_pack_installed",
        message=f"Installed compliance pack '{pack_key}' skeletons ({len(created)} rules, awaiting review).",
        details={"pack": pack_key, "count": len(created), "support_not_certify": SUPPORT_NOT_CERTIFY_NOTICE},
    )
    return created


def upsert_and_review_compliance_rule(
    db: Session,
    *,
    plant_id: str,
    rule_code: str,
    pack: str,
    category: str,
    scope: str,
    title: str,
    parameters: dict[str, Any],
    source_ref: str,
    effective_from_utc: datetime,
    effective_to_utc: datetime | None,
    source_document_text: str | None,
    actor: ActorContext,
) -> ComplianceRule:
    """Activate a compliance rule only after authorized Plant Manager review and explicit source reference."""
    assert_can_edit_config(actor.role, db=db, plant_id=plant_id)
    clean_source = source_ref.strip()
    if not clean_source:
        raise ValueError("A non-empty source_ref is required to activate a compliance rule.")
    if not parameters:
        raise ValueError("Explicit reviewed parameters are required; regulatory defaults are never fabricated.")

    plant = get_plant(db, plant_id)
    now = utcnow()
    rule = db.scalar(
        select(ComplianceRule).where(ComplianceRule.plant_id == plant_id, ComplianceRule.rule_code == rule_code)
    )
    if rule is None:
        rule = ComplianceRule(
            id=str(uuid.uuid4()),
            plant_id=plant_id,
            rule_code=rule_code.strip()[:64],
            pack=pack.strip().lower()[:24],
            category=category.strip().lower()[:48],
            scope=scope.strip().lower()[:64],
            title=title.strip()[:200],
            is_synthetic=plant.is_synthetic,
            created_at_utc=now,
            updated_at_utc=now,
        )
        db.add(rule)

    rule.parameters = dict(parameters)
    rule.source_ref = clean_source[:240]
    rule.status = "reviewed"
    rule.reviewed_by_role = actor.role
    rule.reviewed_by_name = actor.actor_name
    rule.reviewed_by_issuer = actor.issuer
    rule.reviewed_by_subject = actor.subject
    rule.reviewed_at_utc = now
    rule.effective_from_utc = ensure_utc(effective_from_utc)
    rule.effective_to_utc = ensure_utc(effective_to_utc) if effective_to_utc else None
    rule.updated_at_utc = now
    db.flush()

    if source_document_text and source_document_text.strip():
        ingest_knowledge_document(
            db,
            plant_id=plant_id,
            document_code=f"COMP-{rule.rule_code}",
            domain=rule.scope if rule.scope in {"energy", "utilities", "workforce", "ehs"} else "ehs",
            title=f"{rule.title} ({SUPPORT_NOT_CERTIFY_NOTICE})",
            content=f"{SUPPORT_NOT_CERTIFY_NOTICE}\n\n{source_document_text.strip()}",
            source_reference=clean_source,
            effective_from_utc=rule.effective_from_utc,
            effective_to_utc=rule.effective_to_utc,
            is_synthetic=plant.is_synthetic,
            created_by_role=actor.role,
            created_by_name=actor.actor_name,
        )

    _audit_rule_change(
        db,
        plant_id=plant_id,
        actor=actor,
        kind="compliance_rule_reviewed",
        message=f"Compliance rule {rule.rule_code} reviewed and activated with source_ref '{clean_source}'.",
        details={"rule_code": rule.rule_code, "pack": rule.pack, "source_ref": clean_source},
    )
    return rule


def get_active_reviewed_rule(
    db: Session,
    *,
    plant_id: str,
    category: str,
    now_utc: datetime,
) -> tuple[ComplianceRule | None, bool]:
    """Return (active_reviewed_rule, has_unreviewed_draft_rule)."""
    now = ensure_utc(now_utc)
    rows = db.scalars(
        select(ComplianceRule).where(
            ComplianceRule.plant_id == plant_id,
            ComplianceRule.category == category,
        ).order_by(ComplianceRule.updated_at_utc.desc())
    ).all()
    has_draft = any(r.status == "draft" for r in rows)
    for row in rows:
        if row.status != "reviewed" or row.parameters is None or not row.source_ref:
            continue
        if row.effective_from_utc and ensure_utc(row.effective_from_utc) > now:
            continue
        if row.effective_to_utc and ensure_utc(row.effective_to_utc) <= now:
            continue
        return row, has_draft
    return None, has_draft


def _audit_rule_change(
    db: Session,
    *,
    plant_id: str,
    actor: ActorContext,
    kind: str,
    message: str,
    details: dict[str, Any],
) -> None:
    ts = utcnow()
    digest = hashlib.sha256(f"{plant_id}:{kind}:{ts.isoformat()}:{message}".encode("utf-8")).hexdigest()
    db.add(
        AuditEvent(
            plant_id=plant_id,
            case_id=None,
            actor_role=actor.role,
            actor_name=actor.actor_name,
            actor_issuer=actor.issuer,
            actor_subject=actor.subject,
            kind=kind,
            message=message,
            details=details,
            created_at_utc=ts,
            event_hash=digest,
        )
    )
