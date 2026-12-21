"""Persist branch-level activity reconciliation progress."""

import sqlalchemy as sa

from alembic import op

revision = "f83d9a1c6b24"
down_revision = "d5b8c2f19a71"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account_repos",
        sa.Column("activity_reconcile_branch", sa.Text(), nullable=True),
    )
    op.add_column(
        "account_repos",
        sa.Column(
            "activity_reconcile_branch_page",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    op.add_column(
        "account_repos",
        sa.Column(
            "activity_reconcile_branch_index",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("account_repos", "activity_reconcile_branch_index")
    op.drop_column("account_repos", "activity_reconcile_branch_page")
    op.drop_column("account_repos", "activity_reconcile_branch")
