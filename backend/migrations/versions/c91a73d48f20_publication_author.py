"""Capture authenticated GitHub author identity before a possible send.

Revision ID: c91a73d48f20
Revises: b7e1c4d9a603
"""

import sqlalchemy as sa
from alembic import op

revision = "c91a73d48f20"
down_revision = "b7e1c4d9a603"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publication_attempts", sa.Column("github_author_id", sa.BigInteger(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("publication_attempts", "github_author_id")
