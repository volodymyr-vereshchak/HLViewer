"""
GrmuBranch (Філіал ГРМУ) and related DB models.

New hierarchy:
  GrmuBranch
    ├── GrmuBranchDpdCredential  (1:1)
    ├── Lumg                     (branch_id FK)
    ├── GrmuBranchDeviceMapping  (replaces Excel)
    └── VirtualLine              (replaces JSON)
          └── VirtualLineMember  (junction)
"""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional

from sqlalchemy import Index, BigInteger, Uuid
from sqlmodel import Field, Relationship, SQLModel, UniqueConstraint

from .base_model import HlBaseModel, export_uid_field

if TYPE_CHECKING:
    from .lumg_model import Lumg, LumgBase


# ─── GrmuBranch ───────────────────────────────────────────────────────────────


class GrmuBranchBase(HlBaseModel):
    name: str = Field(max_length=255)
    short_name: Optional[str] = Field(default=None, max_length=64)
    region: Optional[str] = Field(default=None, max_length=255)
    active: bool = Field(default=True)


class GrmuBranch(GrmuBranchBase, table=True):
    __tablename__ = "grmu_branch"
    __table_args__ = (
        UniqueConstraint("name", name="uq_grmu_branch_name"),
        UniqueConstraint("export_uid", name="uq_grmu_branch_export_uid"),
        Index("idx_grmu_branch_name", "name"),
        Index("idx_grmu_branch_active", "active"),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    # Identity of the branch ACROSS installations, minted once and carried in
    # the config bundle. `name` cannot do this job: it is unique per database,
    # so a rename at the source would arrive on the central server as a second
    # branch, and two genuinely different branches that happen to share a name
    # would silently merge into one. See services/branch_config_transfer.py.
    export_uid: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_type=Uuid, nullable=False,
    )

    lumgs: List["Lumg"] = Relationship(
        back_populates="branch", cascade_delete=True
    )
    data_path: Optional["BranchDataPath"] = Relationship(
        back_populates="branch", cascade_delete=True
    )
    dpd_credential: Optional["GrmuBranchDpdCredential"] = Relationship(
        back_populates="branch", cascade_delete=True
    )
    device_mappings: List["GrmuBranchDeviceMapping"] = Relationship(
        back_populates="branch", cascade_delete=True
    )
    virtual_lines: List["VirtualLine"] = Relationship(
        back_populates="branch", cascade_delete=True
    )


class GrmuBranchList(GrmuBranchBase):
    id: int


class GrmuBranchCreate(GrmuBranchBase):
    pass


class GrmuBranchUpdate(GrmuBranchBase):
    name: Optional[str] = None
    active: Optional[bool] = None


# ─── GrmuBranchDpdCredential ──────────────────────────────────────────────────


class GrmuBranchDpdCredentialBase(HlBaseModel):
    username: str = Field(max_length=255)
    password: str
    api_base_url: Optional[str] = Field(default=None, max_length=512)
    auth_url: Optional[str] = Field(default=None, max_length=512)
    timeout_sec: int = Field(default=30)


class GrmuBranchDpdCredential(GrmuBranchDpdCredentialBase, table=True):
    __tablename__ = "grmu_branch_dpd_credential"

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    branch_id: int = Field(
        foreign_key="grmu_branch.id",
        unique=True,
        ondelete="CASCADE",
        sa_type=BigInteger,
    )

    branch: "GrmuBranch" = Relationship(back_populates="dpd_credential")


class GrmuBranchDpdCredentialUpdate(GrmuBranchDpdCredentialBase):
    username: Optional[str] = None
    password: Optional[str] = None
    api_base_url: Optional[str] = None
    auth_url: Optional[str] = None
    timeout_sec: Optional[int] = None


# ─── GrmuBranchDeviceMapping ──────────────────────────────────────────────────


class GrmuBranchDeviceMappingBase(HlBaseModel):
    ser_num: int
    mf_dev: int
    type_dev: int
    ch_num: int
    grmu_branch_name: Optional[str] = Field(default=None, max_length=255)
    counterpart: Optional[str] = Field(default=None, max_length=255)
    sector: Optional[str] = Field(default=None, max_length=255)
    status: Optional[str] = Field(default=None, max_length=32)
    status_changed_at: Optional[datetime] = None
    device_type: Optional[str] = None
    manufacturer: Optional[str] = None
    active: Optional[bool] = None


class GrmuBranchDeviceMapping(GrmuBranchDeviceMappingBase, table=True):
    __tablename__ = "grmu_branch_device_mapping"
    __table_args__ = (
        UniqueConstraint(
            "branch_id", "ser_num", "mf_dev", "type_dev", "ch_num",
            name="uq_branch_device",
        ),
        Index("idx_branch_device_mapping_branch", "branch_id"),
        Index("idx_branch_device_mapping_line", "line_id"),
        Index(
            "idx_branch_device_mapping_device",
            "ser_num", "mf_dev", "type_dev", "ch_num",
        ),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    branch_id: int = Field(
        foreign_key="grmu_branch.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    # SET NULL so orphaned mappings remain visible when a line is deleted
    line_id: int | None = Field(
        default=None,
        foreign_key="gas_volume_line.id",
        ondelete="SET NULL",
        sa_type=BigInteger,
    )

    branch: "GrmuBranch" = Relationship(back_populates="device_mappings")


class GrmuBranchDeviceMappingList(GrmuBranchDeviceMappingBase):
    id: int
    branch_id: int
    line_id: Optional[int] = None


class GrmuBranchDeviceMappingCreate(GrmuBranchDeviceMappingBase):
    branch_id: int
    line_id: Optional[int] = None


# ─── VirtualLine ──────────────────────────────────────────────────────────────


class VirtualLineBase(HlBaseModel):
    name: str = Field(max_length=255)
    description: Optional[str] = None
    active: bool = Field(default=True)
    include_in_trends: bool = Field(default=False)


class VirtualLine(VirtualLineBase, table=True):
    __tablename__ = "virtual_line"
    __table_args__ = (
        UniqueConstraint("branch_id", "name", name="uq_virtual_line_branch_name"),
        UniqueConstraint("export_uid", name="uq_virtual_line_export_uid"),
        Index("idx_virtual_line_branch", "branch_id"),
        Index("idx_virtual_line_active", "active"),
        # Created by a migration but never declared here, which is why
        # `alembic check` kept proposing to drop it.
        Index("idx_virtual_line_include_in_trends", "include_in_trends"),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    export_uid: uuid.UUID = export_uid_field()
    branch_id: int = Field(
        foreign_key="grmu_branch.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    lumg_id: int | None = Field(
        default=None, foreign_key="lumg.id", ondelete="SET NULL", sa_type=BigInteger,
    )

    branch: "GrmuBranch" = Relationship(back_populates="virtual_lines")
    lumg: Optional["Lumg"] = Relationship(back_populates="virtual_lines")
    members: List["VirtualLineMember"] = Relationship(
        back_populates="virtual_line", cascade_delete=True
    )


class VirtualLineList(VirtualLineBase):
    id: int
    branch_id: int
    lumg_id: int | None = None
    physical_line_ids: list[int] = []


class VirtualLineCreate(VirtualLineBase):
    branch_id: int
    lumg_id: int | None = None
    physical_line_ids: list[int] = []


# ─── VirtualLineMember ────────────────────────────────────────────────────────


class VirtualLineMember(HlBaseModel, table=True):
    __tablename__ = "virtual_line_member"
    __table_args__ = (
        UniqueConstraint(
            "virtual_line_id", "line_id",
            name="uq_vlm_virtual_line_line",
        ),
        UniqueConstraint(
            "virtual_line_id", "dpd_line_id",
            name="uq_vlm_virtual_line_dpd",
        ),
        Index("idx_vlm_virtual_line", "virtual_line_id"),
        Index("idx_vlm_line", "line_id"),
        Index("idx_vlm_dpd_line", "dpd_line_id"),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    virtual_line_id: int = Field(
        foreign_key="virtual_line.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    # Exactly one of line_id/dpd_line_id is set (ck_vlm_single_line): a ring
    # member is either a physical or a DPD line. Ids never collide across
    # kinds (shared_line_id_seq) — the effective member id is the COALESCE.
    line_id: int | None = Field(
        default=None,
        foreign_key="gas_volume_line.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    dpd_line_id: int | None = Field(
        default=None,
        foreign_key="dpd_line.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    sort_order: int = Field(default=0)

    virtual_line: "VirtualLine" = Relationship(back_populates="members")


class VirtualLineMemberList(HlBaseModel):
    id: int
    virtual_line_id: int
    line_id: int
    sort_order: int


# ─── BranchConfigMapping ──────────────────────────────────────────────────────


class BranchConfigMapping(HlBaseModel, table=True):
    """Maps a GIS name (from ASK.CFG) to a LUMG id in the database."""
    __tablename__ = "branch_config_mapping"
    __table_args__ = (
        UniqueConstraint("branch_id", "gis_name", name="uq_branch_config_mapping"),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    branch_id: int = Field(
        foreign_key="grmu_branch.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    gis_name: str = Field(max_length=255)
    lumg_id: int | None = Field(
        default=None, foreign_key="lumg.id", ondelete="SET NULL", sa_type=BigInteger,
    )


class BranchConfigMappingRead(SQLModel):
    id: int
    branch_id: int
    gis_name: str
    lumg_id: int | None


class BranchConfigMappingUpsert(SQLModel):
    gis_name: str
    lumg_id: int | None


# ─── BranchDataPath ───────────────────────────────────────────────────────────


class BranchDataPath(HlBaseModel, table=True):
    __tablename__ = "branch_data_path"

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    branch_id: int = Field(
        foreign_key="grmu_branch.id", ondelete="CASCADE", unique=True,
        sa_type=BigInteger,
    )
    path: str = Field(max_length=1024)
    active: bool = Field(default=True)

    branch: "GrmuBranch" = Relationship(back_populates="data_path")


class BranchDataPathRead(SQLModel):
    id: int
    branch_id: int
    path: str
    active: bool


class BranchDataPathUpsert(SQLModel):
    path: str
    active: bool = True
