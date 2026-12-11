"""Track merge milestones and baseline existing installations silently."""

import sqlalchemy as sa

from alembic import op

revision = "eeac246bc511"
down_revision = "3bfa970bcf21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("account_repos", sa.Column("milestone_baseline_at", sa.DateTime(), nullable=True))
    # Existing installations may already have posted notices that are no longer in the outbox.
    repositories = sa.table("account_repos", sa.column("milestone_baseline_at", sa.DateTime()))
    baseline = sa.text("CURRENT_TIMESTAMP AT TIME ZONE 'UTC'") if op.get_context().dialect.name == "postgresql" else sa.func.now()
    op.execute(repositories.update().values(milestone_baseline_at=baseline))
    op.add_column("pending_milestone_notices", sa.Column("author_id", sa.BigInteger(), nullable=True))
    op.create_table(
        "milestone_awards",
        sa.Column("owner", sa.String(128), primary_key=True),
        sa.Column("repo", sa.String(128), primary_key=True),
        sa.Column("author_id", sa.BigInteger(), primary_key=True),
        sa.Column("threshold", sa.Integer(), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("milestone_awards")
    op.drop_column("pending_milestone_notices", "author_id")
    op.drop_column("account_repos", "milestone_baseline_at")
