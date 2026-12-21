"""Permanent identity of configuration rows, uid aliases and branch snapshots

A branch's configuration is carried between servers as a JSON bundle
(services/branch_config_transfer.py), and its rows were matched by name: one
renamed at the source arrived as a duplicate.

1. `export_uid` on every table the bundle carries by name, as grmu_branch,
   manufacturer and corector_type already have. Every existing row gets a
   random one of its own.
2. `config_uid_alias` remembers which local row a foreign uid stands for.
3. `branch_config_snapshot` keeps the branch as it was before an import.

downgrade() loses the uids, the aliases and the snapshots. A later upgrade
mints NEW uids, so bundles exported before it no longer match by uid.

Revision ID: c1d5e9a3f7b2
Revises: a9d2f6c4e8b1
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c1d5e9a3f7b2"
down_revision = "a9d2f6c4e8b1"
branch_labels = None
depends_on = None

TABLES = (
    "lumg",
    "gas_volume_calc",
    "gas_volume_line",
    "dpd_line",
    "virtual_line",
    "gas_route",
    "enterprise",
)


def upgrade() -> None:
    for table in TABLES:
        # A volatile default is evaluated per row, so this one statement gives
        # each existing row its own uid. It rewrites the table, but these hold
        # configuration — thousands of rows at most, not archives. The default
        # stays for rows inserted past the models.
        op.add_column(table, sa.Column(
            "export_uid", sa.Uuid(), nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ))
        op.create_unique_constraint(f"uq_{table}_export_uid", table, ["export_uid"])

    op.create_table(
        "config_uid_alias",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("local_uid", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("entity_type", "uid", name="uq_config_uid_alias_type_uid"),
        sa.CheckConstraint(
            "entity_type IN ('lumg', 'gas_volume_calc', 'gas_volume_line', 'dpd_line', "
            "'virtual_line', 'gas_route', 'enterprise', 'manufacturer', 'corector_type')",
            name="ck_config_uid_alias_entity_type",
        ),
    )
    op.create_table(
        "branch_config_snapshot",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("branch_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("bundle_version", sa.Integer(), nullable=False),
        sa.Column("bundle", postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["branch_id"], ["grmu_branch.id"], ondelete="CASCADE"),
    )
    op.create_index(
        "idx_branch_config_snapshot_branch", "branch_config_snapshot", ["branch_id", "id"]
    )


def downgrade() -> None:
    op.drop_table("branch_config_snapshot")
    op.drop_table("config_uid_alias")
    for table in reversed(TABLES):
        op.drop_constraint(f"uq_{table}_export_uid", table, type_="unique")
        op.drop_column(table, "export_uid")
