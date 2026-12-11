"""Persist deletion intent before deleting independently stored checkpoints.

Revision ID: c80e10e23a91
Revises: bb3b32fc4207
"""

import sqlalchemy as sa
from alembic import op

revision = "c80e10e23a91"
down_revision = "bb3b32fc4207"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "reviews",
        sa.Column(
            "deletion_requested", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )


def downgrade() -> None:
    op.drop_column("reviews", "deletion_requested")
