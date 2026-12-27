"""Allow multiple publication decisions for findings in one review draft.

Revision ID: e9c4b2a1d705
Revises: c91a73d48f20
"""

from alembic import op

revision = "e9c4b2a1d705"
down_revision = "c91a73d48f20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_decision_draft", "decisions", type_="unique")


def downgrade() -> None:
    op.create_unique_constraint(
        "uq_decision_draft",
        "decisions",
        ["review_id", "draft_revision"],
    )
