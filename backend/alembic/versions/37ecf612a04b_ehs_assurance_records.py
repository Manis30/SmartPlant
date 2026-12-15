"""Version site risk matrices and retain incident review and inspection records."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.db.rls import force_tenant_rls

revision = "37ecf612a04b"
down_revision = "b6ad19c87f23"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ehs_risk_matrices",
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("matrix", JSONB, nullable=False),
        sa.Column("source_reference", sa.String(240), nullable=False),
        sa.Column("reviewer_issuer", sa.String(255), nullable=False),
        sa.Column("reviewer_subject", sa.String(255), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "ehs_assurance_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("plant_id", sa.String(32), sa.ForeignKey("plants.id"), nullable=False),
        sa.Column("incident_id", sa.String(36), sa.ForeignKey("ehs_incidents.id"), nullable=False),
        sa.Column("record_kind", sa.String(24), nullable=False),
        sa.Column("idempotency_key", sa.String(120), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("matrix_version", sa.Integer(), nullable=True),
        sa.Column("evidence_ids", JSONB, nullable=False),
        sa.Column("result", JSONB, nullable=False),
        sa.Column("actor_issuer", sa.String(255), nullable=False),
        sa.Column("actor_subject", sa.String(255), nullable=False),
        sa.Column("observed_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["plant_id", "matrix_version"], ["ehs_risk_matrices.plant_id", "ehs_risk_matrices.version"]),
        sa.UniqueConstraint("plant_id", "incident_id", "idempotency_key", name="uq_ehs_assurance_event"),
        sa.CheckConstraint(
            "record_kind IN ('risk_assessment','inspection','investigation') AND "
            "((record_kind = 'risk_assessment') = (matrix_version IS NOT NULL))",
            name="ck_ehs_assurance_kind_matrix",
        ),
    )
    op.create_index("ix_ehs_assurance_incident_kind_time", "ehs_assurance_records",
                    ["plant_id", "incident_id", "record_kind", "observed_at_utc"])
    scope = "NULLIF(current_setting('smartplant.plant_id', true), '')"
    force_tenant_rls(op.get_bind(), "ehs_risk_matrices", f"ehs_risk_matrices.plant_id = {scope}")
    force_tenant_rls(
        op.get_bind(), "ehs_assurance_records", f"""ehs_assurance_records.plant_id = {scope}
        AND EXISTS (SELECT 1 FROM public.ehs_incidents i
            WHERE i.id = ehs_assurance_records.incident_id
              AND i.plant_id = ehs_assurance_records.plant_id
              AND i.is_synthetic = ehs_assurance_records.is_synthetic)
        AND (ehs_assurance_records.matrix_version IS NULL OR EXISTS (
            SELECT 1 FROM public.ehs_risk_matrices m
            WHERE m.version = ehs_assurance_records.matrix_version
              AND m.plant_id = ehs_assurance_records.plant_id
              AND m.is_synthetic = ehs_assurance_records.is_synthetic))""",
    )


def downgrade() -> None:
    op.drop_table("ehs_assurance_records")
    op.drop_table("ehs_risk_matrices")
