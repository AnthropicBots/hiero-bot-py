"""Track contributor activity by UTC calendar day."""

import sqlalchemy as sa

from alembic import op

revision = "f6a1c9d42b70"
down_revision = "eeac246bc511"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account_repos",
        sa.Column(
            "activity_backfill_page",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )

    op.create_table(
        "contributor_activity_days",
        sa.Column("owner", sa.String(128), nullable=False),
        sa.Column("repo", sa.String(128), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("activity_date", sa.Date(), nullable=False),
        sa.PrimaryKeyConstraint(
            "owner",
            "repo",
            "user_id",
            "activity_date",
        ),
    )


def downgrade() -> None:
    op.drop_table("contributor_activity_days")
    op.drop_column("account_repos", "activity_backfill_page")
