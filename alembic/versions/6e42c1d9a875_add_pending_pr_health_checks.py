"""Add pending CI-aware PR health checks.

Revision ID: 6e42c1d9a875
Revises: f6a1c9d42b70
"""

import sqlalchemy as sa

from alembic import op

revision = "6e42c1d9a875"
down_revision = "f6a1c9d42b70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("pr_health_scores") as batch:
        batch.alter_column("has_tests", existing_type=sa.Boolean(), nullable=True)

    op.create_table(
        "pending_pr_health_checks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("repo", sa.String(length=128), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("head_sha", sa.String(length=40), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("run_after", sa.DateTime(), nullable=False),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.UniqueConstraint("owner", "repo", "pr_number", "head_sha", name="uq_pending_pr_health_head"),
    )
    op.create_index("ix_pending_pr_health_checks_run_after", "pending_pr_health_checks", ["run_after"])


def downgrade() -> None:
    op.drop_index("ix_pending_pr_health_checks_run_after", table_name="pending_pr_health_checks")
    op.drop_table("pending_pr_health_checks")

    scores = sa.table("pr_health_scores", sa.column("has_tests", sa.Boolean()))
    op.execute(scores.update().where(scores.c.has_tests.is_(None)).values(has_tests=False))
    with op.batch_alter_table("pr_health_scores") as batch:
        batch.alter_column("has_tests", existing_type=sa.Boolean(), nullable=False)
