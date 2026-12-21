"""add contributor progression state

Revision ID: a5a82476c501
Revises: c9e7a4b2d610
Create Date: 2026-12-21 18:29:20.801258

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a5a82476c501"
down_revision: str | None = "c9e7a4b2d610"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "contributor_progressions",
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("repo", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("highest_announced_role", sa.String(length=32), nullable=True),
        sa.Column(
            "max_active_days_threshold",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "owner",
            "repo",
            "user_id",
            name="pk_contributor_progressions",
        ),
    )


def downgrade() -> None:
    op.drop_table("contributor_progressions")
