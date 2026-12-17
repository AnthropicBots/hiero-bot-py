"""Store the PR health CI result.

Revision ID: a0c58b3d7e24
Revises: 6e42c1d9a875
"""

import sqlalchemy as sa

from alembic import op

revision = "a0c58b3d7e24"
down_revision = "6e42c1d9a875"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pr_health_scores", sa.Column("ci_passing", sa.Boolean(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pr_health_scores") as batch:
        batch.drop_column("ci_passing")
