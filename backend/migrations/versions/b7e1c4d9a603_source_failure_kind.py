"""Preserve sanitized GitHub failure categories for source outcomes.

Revision ID: b7e1c4d9a603
Revises: f12e18d7a901
"""

import sqlalchemy as sa
from alembic import op

revision = "b7e1c4d9a603"
down_revision = "f12e18d7a901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("source_outcomes", sa.Column("failure_kind", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("source_outcomes", "failure_kind")
