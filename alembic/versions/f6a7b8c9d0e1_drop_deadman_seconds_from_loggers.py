"""drop deadman_seconds from loggers

OpenRVDAS now takes a logger's deadman threshold from its ActivityWriter
(OpenRVDAS #808), which reports it in status:activity:<logger>, so the
per-logger column added by e5f6a7b8c9d0 is no longer read or written (#126).
That migration stays in the history because installs that ran it already
have the column.

batch_alter_table, so SQLite versions without ALTER TABLE ... DROP COLUMN
can run it too.

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-23

"""

from alembic import op
import sqlalchemy as sa

revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("loggers") as batch_op:
        batch_op.drop_column("deadman_seconds")


def downgrade() -> None:
    with op.batch_alter_table("loggers") as batch_op:
        batch_op.add_column(sa.Column("deadman_seconds", sa.Float(), nullable=True))
