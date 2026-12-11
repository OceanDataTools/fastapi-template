"""add deadman_seconds to loggers

Revision ID: e5f6a7b8c9d0
Revises: a7c4e9d2b813
Create Date: 2026-12-11

"""

from alembic import op
import sqlalchemy as sa

revision = "e5f6a7b8c9d0"
down_revision = "a7c4e9d2b813"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("loggers", sa.Column("deadman_seconds", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("loggers", "deadman_seconds")
