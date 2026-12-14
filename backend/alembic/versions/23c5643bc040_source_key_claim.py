"""Reserve source keys permanently and preserve existing event history."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "23c5643bc040"
down_revision = "17dc0531da83"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("source_events", sa.Column(
        "claims_idempotency_key", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("source_events", sa.Column("result_payload", JSONB()))
    op.execute("ALTER TABLE source_events NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        UPDATE source_events SET claims_idempotency_key = true WHERE id IN (
            SELECT DISTINCT ON (plant_id, source_domain, idempotency_key) id
            FROM source_events
            WHERE dedupe_status IN ('accepted', 'stale_rejected')
            ORDER BY plant_id, source_domain, idempotency_key, received_at_utc, id
        )
    """)
    op.execute("ALTER TABLE source_events FORCE ROW LEVEL SECURITY")
    op.create_index(
        "uq_source_events_claimed_key", "source_events", ["plant_id", "source_domain", "idempotency_key"],
        unique=True, postgresql_where=sa.text("claims_idempotency_key"),
    )


def downgrade():
    op.drop_index("uq_source_events_claimed_key", table_name="source_events")
    op.drop_column("source_events", "result_payload")
    op.drop_column("source_events", "claims_idempotency_key")
