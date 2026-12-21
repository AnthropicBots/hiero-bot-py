"""add progression notification outbox

Revision ID: d8f3a1c6b902
Revises: a5a82476c501
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d8f3a1c6b902"
down_revision: str | None = "a5a82476c501"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Rename the historical column to match the current model.
    op.alter_column(
        "contributor_progressions",
        "max_active_days_threshold",
        new_column_name="max_active_days_seen",
        existing_type=sa.Integer(),
        existing_nullable=False,
    )

    # Create the durable progression notification outbox.
    op.create_table(
        "progression_notifications",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("repo", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "owner",
            "repo",
            "user_id",
            "role",
            name="uq_progression_notification_contributor_role",
        ),
    )

    op.create_index(
        "ix_progression_notifications_next_attempt_at",
        "progression_notifications",
        ["next_attempt_at"],
    )

    op.create_index(
        "ix_progression_notification_due",
        "progression_notifications",
        ["status", "next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_progression_notification_due",
        table_name="progression_notifications",
    )
    op.drop_index(
        "ix_progression_notifications_next_attempt_at",
        table_name="progression_notifications",
    )
    op.drop_table("progression_notifications")

    # Restore the historical column name.
    op.alter_column(
        "contributor_progressions",
        "max_active_days_seen",
        new_column_name="max_active_days_threshold",
        existing_type=sa.Integer(),
        existing_nullable=False,
    )
