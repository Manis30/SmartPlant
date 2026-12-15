"""Plant-scoped review records separate from operational clearance state."""
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EhsRiskMatrix(Base):
    __tablename__ = "ehs_risk_matrices"

    plant_id: Mapped[str] = mapped_column(String(32), ForeignKey("plants.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    matrix: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source_reference: Mapped[str] = mapped_column(String(240), nullable=False)
    reviewer_issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    reviewer_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EhsAssuranceRecord(Base):
    __tablename__ = "ehs_assurance_records"
    __table_args__ = (
        ForeignKeyConstraint(["plant_id", "matrix_version"], ["ehs_risk_matrices.plant_id", "ehs_risk_matrices.version"]),
        UniqueConstraint("plant_id", "incident_id", "idempotency_key", name="uq_ehs_assurance_event"),
        CheckConstraint(
            "record_kind IN ('risk_assessment','inspection','investigation') AND "
            "((record_kind = 'risk_assessment') = (matrix_version IS NOT NULL))",
            name="ck_ehs_assurance_kind_matrix",
        ),
        Index("ix_ehs_assurance_incident_kind_time", "plant_id", "incident_id", "record_kind", "observed_at_utc"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plant_id: Mapped[str] = mapped_column(String(32), ForeignKey("plants.id"), nullable=False)
    incident_id: Mapped[str] = mapped_column(String(36), ForeignKey("ehs_incidents.id"), nullable=False)
    record_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(120), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    matrix_version: Mapped[int | None] = mapped_column(Integer)
    evidence_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    actor_issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    observed_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False)
