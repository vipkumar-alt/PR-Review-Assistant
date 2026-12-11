"""Persist source acquisition outcomes separately from scope decisions.

Revision ID: e6439a72be10
Revises: d5f0a8e01234
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e6439a72be10"
down_revision = "d5f0a8e01234"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "source_outcomes",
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
        sa.Column("side", sa.String(5), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.UniqueConstraint(
            "review_id",
            "source_repo",
            "revision",
            "path",
            "side",
            name="uq_source_outcome_snapshot",
        ),
        sa.CheckConstraint("side IN ('LEFT','RIGHT')", name="ck_source_outcome_side"),
        sa.CheckConstraint(
            "status IN ('available','not_present','unavailable','unsafe','binary','oversized',"
            "'budget_exhausted','incomplete_tree','provider_error','invalid_response')",
            name="ck_source_outcome_status",
        ),
    )


def downgrade() -> None:
    op.drop_table("source_outcomes")
