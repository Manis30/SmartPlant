"""Track queued actors, work execution identities and panel outage notifications."""
from alembic import op
import sqlalchemy as sa

revision = "69f6c32df8ac"
down_revision = "566dc19bea63"
branch_labels = None
depends_on = None

_IDENTITIES = {
    "event_ingest_jobs": ("actor_issuer", "actor_subject"),
    "work_actions": ("started_by_issuer", "started_by_subject", "completed_by_issuer", "completed_by_subject"),
}


def upgrade():
    for table, columns in _IDENTITIES.items():
        for name in columns:
            op.add_column(table, sa.Column(name, sa.String(255)))
    op.add_column("ehs_panel_heartbeats", sa.Column("connectivity_alerted_at_utc", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("ehs_panel_heartbeats", "connectivity_alerted_at_utc")
    for table, columns in _IDENTITIES.items():
        for name in columns:
            op.drop_column(table, name)
