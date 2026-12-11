"""Persist captured comparison and changed-file metadata.

Revision ID: f84d62a718bc
Revises: e6439a72be10
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f84d62a718bc"
down_revision = "e6439a72be10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("reviews", sa.Column("snapshot_data", postgresql.JSONB(), nullable=True))
    op.add_column("review_files", sa.Column("file_data", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("review_files", "file_data")
    op.drop_column("reviews", "snapshot_data")
