"""drop telegram_users

Telegram and email notifications were removed from the project; the table of
Telegram subscribers has no reader or writer left. Its rows are dropped with
it (approved) — if notifications ever come back they will be rebuilt from
scratch.

downgrade() recreates the table empty, exactly as it stood at b8d2f4a6c0e1:
created in 089898b167d1 and widened to bigint (id, user_id and the id
sequence) in d7e8f9a0b1c2. The subscriber rows are not restored.

Revision ID: a9d2f6c4e8b1
Revises: b8d2f4a6c0e1
Create Date: 2026-12-17
"""
from alembic import op
import sqlalchemy as sa

revision = "a9d2f6c4e8b1"
down_revision = "b8d2f4a6c0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # DROP TABLE also drops the owned telegram_users_id_seq.
    op.execute("DROP TABLE IF EXISTS telegram_users")


def downgrade() -> None:
    op.create_table(
        "telegram_users",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
    )
