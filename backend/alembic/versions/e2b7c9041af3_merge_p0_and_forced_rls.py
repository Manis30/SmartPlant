"""Merge the P0 safety and forced-RLS migration branches.

Revision ID: e2b7c9041af3
Revises: a17c9e4b2d61, d4a81f6c2e90
"""
from typing import Sequence, Union


revision: str = "e2b7c9041af3"
down_revision: Union[str, Sequence[str], None] = ("a17c9e4b2d61", "d4a81f6c2e90")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    raise RuntimeError("This merge revision is retained to keep the security migration history linear.")
