"""Persist review scope without source text.

Revision ID: a8b1d65e0c21
Revises: f84d62a718bc
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a8b1d65e0c21"
down_revision = "f84d62a718bc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("review_files", sa.Column("scope_data", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("review_files", "scope_data")
