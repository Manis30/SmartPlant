"""add a per-plant hash chain to audit events

Revision ID: c3a91e7d6b20
Revises: b8d20f7a31c4
Create Date: 2026-12-10
"""
import hashlib
import json
from datetime import timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c3a91e7d6b20"
down_revision: Union[str, None] = "b8d20f7a31c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

GENESIS_HASH = "0" * 64


def _hash(row, previous_hash: str) -> str:
    created = row["created_at_utc"]
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    else:
        created = created.astimezone(timezone.utc)
    payload = {
        "event_id": row["id"],
        "plant_id": row["plant_id"],
        "case_id": row["case_id"],
        "actor_role": row["actor_role"],
        "actor_name": row["actor_name"],
        "kind": row["kind"],
        "message": row["message"],
        "details": row["details"] or {},
        "created_at_utc": created.isoformat(),
        "previous_hash": previous_hash,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def upgrade() -> None:
    op.add_column("audit_events", sa.Column("previous_hash", sa.String(length=64), nullable=True))
    op.add_column("audit_events", sa.Column("event_hash", sa.String(length=64), nullable=True))
    bind = op.get_bind()
    audit = sa.table(
        "audit_events",
        sa.column("id", sa.Integer),
        sa.column("plant_id", sa.String),
        sa.column("case_id", sa.String),
        sa.column("actor_role", sa.String),
        sa.column("actor_name", sa.String),
        sa.column("kind", sa.String),
        sa.column("message", sa.Text),
        sa.column("details", sa.JSON),
        sa.column("created_at_utc", sa.DateTime(timezone=True)),
        sa.column("previous_hash", sa.String),
        sa.column("event_hash", sa.String),
    )
    previous_by_plant: dict[str, str] = {}
    rows = bind.execute(sa.select(audit).order_by(audit.c.plant_id, audit.c.id)).mappings()
    for row in rows:
        previous_hash = previous_by_plant.get(row["plant_id"], GENESIS_HASH)
        event_hash = _hash(row, previous_hash)
        bind.execute(
            audit.update().where(audit.c.id == row["id"]).values(previous_hash=previous_hash, event_hash=event_hash)
        )
        previous_by_plant[row["plant_id"]] = event_hash
    op.create_index("uq_audit_events_event_hash", "audit_events", ["event_hash"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_audit_events_event_hash", table_name="audit_events")
    op.drop_column("audit_events", "event_hash")
    op.drop_column("audit_events", "previous_hash")
