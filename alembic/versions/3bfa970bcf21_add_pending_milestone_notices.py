"""Persist contribution milestone announcements before contacting GitHub.

Revision ID: 3bfa970bcf21
Revises: e17f52bc4880
"""

import sqlalchemy as sa

from alembic import op

revision = "3bfa970bcf21"
down_revision = "e17f52bc4880"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pending_milestone_notices",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner", sa.String(128), nullable=False),
        sa.Column("repo", sa.String(128), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("login", sa.String(128), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("history_pending", sa.Boolean(), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("post_started", sa.Boolean(), nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_pending_milestone_notices_available_at", "pending_milestone_notices", ["available_at"])


def downgrade() -> None:
    op.drop_table("pending_milestone_notices")
