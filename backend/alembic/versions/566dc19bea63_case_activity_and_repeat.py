"""Track relevant case activity and link a new case to its closed predecessor."""
from alembic import op
import sqlalchemy as sa

revision = "566dc19bea63"
down_revision = "46cf28d563a3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("incident_cases", sa.Column("last_event_at_utc", sa.DateTime(timezone=True)))
    op.add_column("incident_cases", sa.Column("repeat_of_case_id", sa.String(36)))
    op.create_unique_constraint("uq_incident_cases_plant_id_id", "incident_cases", ["plant_id", "id"])
    op.create_foreign_key(
        "fk_incident_cases_repeat_same_plant", "incident_cases", "incident_cases",
        ["plant_id", "repeat_of_case_id"], ["plant_id", "id"],
    )
    op.create_index("ix_incident_cases_plant_last_event", "incident_cases", ["plant_id", "last_event_at_utc"])
    for table in ("incident_cases", "source_events"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        UPDATE incident_cases AS c
        SET last_event_at_utc = activity.latest
        FROM (
            SELECT case_id, plant_id, is_synthetic, max(occurred_at_utc) AS latest
            FROM source_events
            WHERE dedupe_status = 'accepted' AND quality_status = 'good' AND case_id IS NOT NULL
            GROUP BY case_id, plant_id, is_synthetic
        ) AS activity
        WHERE activity.case_id = c.id AND activity.plant_id = c.plant_id
          AND activity.is_synthetic = c.is_synthetic
    """)
    for table in ("source_events", "incident_cases"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade():
    op.drop_index("ix_incident_cases_plant_last_event", table_name="incident_cases")
    op.drop_constraint("fk_incident_cases_repeat_same_plant", "incident_cases", type_="foreignkey")
    op.drop_constraint("uq_incident_cases_plant_id_id", "incident_cases", type_="unique")
    op.drop_column("incident_cases", "repeat_of_case_id")
    op.drop_column("incident_cases", "last_event_at_utc")
