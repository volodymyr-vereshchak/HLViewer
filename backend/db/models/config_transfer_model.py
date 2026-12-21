"""What carrying a branch's configuration between servers remembers: which
foreign rows are which local ones, and what the branch looked like before each
import (services/branch_config_transfer.py).

Not API schemas. A snapshot holds device and ДПД passwords.
"""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, Column, Index, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel, UniqueConstraint

# The tables whose rows have an `export_uid` a bundle refers to. A new kind
# needs a migration of ck_config_uid_alias_entity_type.
CONFIG_UID_ENTITY_TYPES = (
    "lumg",
    "gas_volume_calc",
    "gas_volume_line",
    "dpd_line",
    "virtual_line",
    "gas_route",
    "enterprise",
    "manufacturer",
    "corector_type",
)


class ConfigUidAlias(SQLModel, table=True):
    """"The row known elsewhere as `uid` is the one here with `local_uid`."

    Two branches may have created the same manufacturer or model on their own,
    each with its own uid; a row here can only carry one of them, and the others
    are remembered in this table.

    `local_uid` is deliberately not a foreign key — it points into nine tables.
    Once its row is deleted the alias means nothing, and readers ignore it.
    """

    __tablename__ = "config_uid_alias"
    __table_args__ = (
        UniqueConstraint("entity_type", "uid", name="uq_config_uid_alias_type_uid"),
        CheckConstraint(
            "entity_type IN ("
            + ", ".join(f"'{kind}'" for kind in CONFIG_UID_ENTITY_TYPES)
            + ")",
            name="ck_config_uid_alias_entity_type",
        ),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    entity_type: str = Field(sa_type=Text)
    uid: uuid.UUID = Field(sa_type=Uuid)
    local_uid: uuid.UUID = Field(sa_type=Uuid)
    created_at: datetime = Field(default_factory=datetime.now)


class BranchConfigSnapshotInfo(SQLModel):
    """A snapshot without its bundle: what a list shows."""

    id: int
    branch_id: int
    created_at: datetime
    created_by: str
    reason: str
    bundle_version: int


class BranchConfigSnapshot(SQLModel, table=True):
    """The branch's own export, taken before an import so it can be undone."""

    __tablename__ = "branch_config_snapshot"
    __table_args__ = (
        Index("idx_branch_config_snapshot_branch", "branch_id", "id"),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    branch_id: int = Field(
        foreign_key="grmu_branch.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    created_at: datetime = Field(default_factory=datetime.now)
    # The name, not a reference: it must outlive the account.
    created_by: str = Field(sa_type=Text)
    reason: str = Field(sa_type=Text)
    bundle_version: int
    # Holds passwords: out of repr, so out of any log that prints the row.
    bundle: dict = Field(repr=False, sa_column=Column(JSONB, nullable=False))
