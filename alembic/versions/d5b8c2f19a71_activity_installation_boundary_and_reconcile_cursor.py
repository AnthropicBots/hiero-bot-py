"""Persist activity tracking boundary and reconciliation cursor."""

import sqlalchemy as sa

from alembic import op

revision = "d5b8c2f19a71"
down_revision = "f6a1c9d42b70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("installed_at", sa.DateTime(timezone=True), nullable=True),
    )
    accounts = sa.table(
        "accounts",
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("installed_at", sa.DateTime(timezone=True)),
    )
    op.execute(
        accounts.update()
        .where(accounts.c.installed_at.is_(None))
        .values(installed_at=accounts.c.created_at)
    )
    with op.batch_alter_table("accounts") as batch_op:
        batch_op.alter_column("installed_at", nullable=False)

    op.add_column(
        "account_repos",
        sa.Column("activity_reconcile_source", sa.String(16), nullable=True),
    )
    op.add_column(
        "account_repos",
        sa.Column(
            "activity_reconcile_page",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "account_repos",
        sa.Column(
            "activity_reconcile_since",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("account_repos", "activity_reconcile_since")
    op.drop_column("account_repos", "activity_reconcile_page")
    op.drop_column("account_repos", "activity_reconcile_source")
    op.drop_column("accounts", "installed_at")
