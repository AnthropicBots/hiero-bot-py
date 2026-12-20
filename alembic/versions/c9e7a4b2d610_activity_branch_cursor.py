"""Persist GraphQL cursor for activity branch reconciliation."""

import sqlalchemy as sa

from alembic import op

revision = "c9e7a4b2d610"
down_revision = "c0d33f27a9b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account_repos",
        sa.Column(
            "activity_reconcile_branch_cursor",
            sa.Text(),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column(
        "account_repos",
        "activity_reconcile_branch_cursor",
    )
