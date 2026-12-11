"""Track review event retention for replay gap detection.

Revision ID: d5f0a8e01234
Revises: c80e10e23a91
"""

import sqlalchemy as sa
from alembic import op

revision = "d5f0a8e01234"
down_revision = "c80e10e23a91"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "reviews",
        sa.Column("events_pruned_through", sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("reviews", "events_pruned_through")
