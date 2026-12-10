from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc
from app.models import IncidentCase, Plant, PlantKnowledgeDocument


_STOP_WORDS = {
    "about", "after", "before", "could", "from", "have", "into", "line", "plant", "should",
    "that", "their", "there", "these", "this", "under", "were", "when", "with", "would",
}


def find_relevant_plant_documents(
    db: Session,
    case: IncidentCase,
    *,
    now_utc: datetime,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return short, plant-scoped, effective SOP excerpts with source/version citations."""
    plant = db.get(Plant, case.plant_id)
    if not plant:
        return []
    domain = (case.primary_domain or "").lower()
    domains = {domain}
    if domain in {"energy", "utilities"}:
        domains.update({"energy", "utilities"})
    involved = {str(item).lower() for item in (case.domains_involved or [])}
    domains.update(involved)
    rows = db.scalars(
        select(PlantKnowledgeDocument).where(
            PlantKnowledgeDocument.plant_id == case.plant_id,
            PlantKnowledgeDocument.is_active.is_(True),
            PlantKnowledgeDocument.domain.in_(domains),
            PlantKnowledgeDocument.effective_from_utc <= ensure_utc(now_utc),
            or_(PlantKnowledgeDocument.effective_to_utc.is_(None), PlantKnowledgeDocument.effective_to_utc > ensure_utc(now_utc)),
            *([] if plant.is_synthetic else [PlantKnowledgeDocument.is_synthetic.is_(False)]),
        ).order_by(PlantKnowledgeDocument.domain, PlantKnowledgeDocument.document_code, PlantKnowledgeDocument.version.desc())
        .limit(200)
    ).all()
    query_text = " ".join([
        case.case_code or "", case.primary_domain or "", case.title or "", case.cause or "",
        " ".join(case.affected_assets or []), " ".join(case.affected_lines or []),
    ]).lower()
    tokens = {word for word in re.findall(r"[a-z0-9][a-z0-9._-]{2,}", query_text) if word not in _STOP_WORDS}
    ranked: list[tuple[int, PlantKnowledgeDocument, list[str]]] = []
    for doc in rows:
        text = f"{doc.title} {doc.content}".lower()
        matches = sorted(term for term in tokens if term in text)
        if not matches:
            continue
        title_text = doc.title.lower()
        score = 4 * sum(1 for term in matches if term in title_text) + len(matches)
        ranked.append((score, doc, matches))
    ranked.sort(key=lambda item: (item[0], item[1].effective_from_utc), reverse=True)
    results: list[dict[str, Any]] = []
    for score, doc, matches in ranked[: max(1, min(10, limit))]:
        content = doc.content
        lower = content.lower()
        term = next((match for match in matches if match in lower), None)
        start = max(0, lower.find(term) - 180) if term else 0
        excerpt = content[start : start + 520].strip()
        if start > 0:
            excerpt = "…" + excerpt
        if start + 520 < len(content):
            excerpt += "…"
        results.append({
            "document_code": doc.document_code,
            "version": doc.version,
            "domain": doc.domain,
            "title": doc.title,
            "source_reference": doc.source_reference,
            "effective_from_utc": ensure_utc(doc.effective_from_utc).isoformat(),
            "relevance_score": score,
            "matched_terms": matches[:12],
            "excerpt": excerpt,
            "is_synthetic": doc.is_synthetic,
            "advisory_only": True,
        })
    return results
