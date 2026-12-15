"""Restore the predecessor referenced by the production source revision.

The Git commit 95f3f1e introduced no schema operations. At that commit
f2a3b4c5d6e7 was the repository's migration head.
"""

revision = "95f3f1e"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
