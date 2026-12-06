"""weather_job: trigger of the current/last run and failed attempt counter

Revision ID: e7a3c9f1b5d2
Revises: c5e7a9b1d3f6
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "e7a3c9f1b5d2"
down_revision = "c5e7a9b1d3f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 'auto' (scheduled run, incl. retries) or 'manual' (the "run now" button).
    op.add_column(
        "weather_job",
        sa.Column("trigger", sa.String(length=16), nullable=False, server_default="auto"),
    )
    # Consecutive failed scheduled attempts in the current daily cycle.
    op.add_column(
        "weather_job",
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("weather_job", "failed_attempts")
    op.drop_column("weather_job", "trigger")
