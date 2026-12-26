"""add revision to last_update

Other processes notice a change by watching last_update. They compared its
timestamp, which on SQLite has one-second resolution, so a second change
within the same second as one already seen was missed (#104). They now
compare this revision, which every change increments in the database.

The row is created here if there's none yet, so changes only ever update
it: two processes can't then both insert one.

batch_alter_table, so older SQLite versions can run it too.

Revision ID: 0fdae20d425c
Revises: f6a7b8c9d0e1
Create Date: 2026-12-26

"""

from alembic import op
import sqlalchemy as sa

revision = "0fdae20d425c"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("last_update") as batch_op:
        batch_op.add_column(
            sa.Column("revision", sa.Integer(), server_default="0", nullable=False)
        )
    op.execute(
        "INSERT INTO last_update (revision) "
        "SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM last_update)"
    )


def downgrade() -> None:
    with op.batch_alter_table("last_update") as batch_op:
        batch_op.drop_column("revision")
