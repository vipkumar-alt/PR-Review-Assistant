"""Record source ranges returned for later evidence validation.

Revision ID: b912f40c7721
Revises: a8b1d65e0c21
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b912f40c7721"
down_revision = "a8b1d65e0c21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "retrieved_ranges",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "review_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("reviews.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_repo", sa.Text(), nullable=False),
        sa.Column("revision", sa.String(64), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint(
            "review_id",
            "source_repo",
            "revision",
            "path",
            "start_line",
            "end_line",
            "content_hash",
            name="uq_retrieved_range",
        ),
        sa.CheckConstraint(
            "start_line >= 1 AND end_line >= start_line", name="ck_retrieved_range_lines"
        ),
    )


def downgrade() -> None:
    op.drop_table("retrieved_ranges")
