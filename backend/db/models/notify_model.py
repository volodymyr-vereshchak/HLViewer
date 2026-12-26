"""Alarm notifications: the preset the admin keeps and what each user follows.

Design: `docs/design/alarm-notifications-v1.md`, one folder above this repository.

The events themselves stay in `sys_archive`. Nothing here remembers what was
sent or to which phone: on/off lives in the app, and "new" is computed from
`sys_archive.created_at` against the moment the phone last checked.
"""
from typing import Optional

from sqlalchemy import BigInteger, CheckConstraint, Index
from sqlmodel import Field, SQLModel, UniqueConstraint

from .base_model import HlBaseModel

# A device closes an alarm with the code of its start minus this.
END_CODE_OFFSET = 128


# ─── The preset ───────────────────────────────────────────────────────────────


class NotifyAlarmBase(HlBaseModel):
    name_uk: str = Field(max_length=255)
    name_ru: str = Field(max_length=255)
    description_uk: Optional[str] = Field(default=None, max_length=500)
    description_ru: Optional[str] = Field(default=None, max_length=500)
    # Followed by users who have never touched their list.
    default_on: bool = Field(default=True)
    # Off: hidden from users and never reported; their choice of it is kept.
    active: bool = Field(default=True)
    sort_order: int = Field(default=0)


class NotifyAlarm(NotifyAlarmBase, table=True):
    """One kind of alarm a user can follow, covering many device codes."""

    __tablename__ = "notify_alarm"

    id: Optional[int] = Field(default=None, primary_key=True, sa_type=BigInteger)


class NotifyAlarmCode(HlBaseModel, table=True):
    """A device code that means this alarm, on one type of calculator.

    The same number means different things on different types, so the type is
    part of the key. `gas_volume_calc_type_id` holds `gas_vol_calc_type.type_id`
    (9, 29, 33…), as `sys_type` does. It is not a foreign key for the same
    reason as there: the dictionaries are loaded after the migrations, and an
    empty database would refuse the seed.
    """

    __tablename__ = "notify_alarm_code"
    __table_args__ = (
        UniqueConstraint(
            "gas_volume_calc_type_id", "start_code", name="uq_notify_alarm_code_type_start",
        ),
        # Together with the unique start this makes the end unique as well, so
        # an event can never belong to two alarms through its end code.
        CheckConstraint(
            f"end_code IS NULL OR end_code = start_code - {END_CODE_OFFSET}",
            name="ck_notify_alarm_code_end",
        ),
        Index("idx_notify_alarm_code_alarm", "alarm_id"),
    )

    id: Optional[int] = Field(default=None, primary_key=True, sa_type=BigInteger)
    alarm_id: int = Field(
        foreign_key="notify_alarm.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    gas_volume_calc_type_id: int = Field(sa_type=BigInteger)
    start_code: int = Field(sa_type=BigInteger)
    # NULL: no code reports the end, the event is over as soon as it begins.
    end_code: Optional[int] = Field(default=None, sa_type=BigInteger)


# ─── What a user follows ──────────────────────────────────────────────────────


class NotifyUserSettings(HlBaseModel, table=True):
    """Whether the user has ever saved a choice, separately for each half.

    An empty choice and a choice never made look the same in the tables below.
    The halves are separate because the screen saves them separately: picking
    lines must not freeze today's default alarms into a personal list.
    """

    __tablename__ = "notify_user_settings"

    user_id: int = Field(
        primary_key=True, foreign_key="app_user.id", ondelete="CASCADE",
        sa_type=BigInteger,
    )
    alarms_configured: bool = Field(default=False)
    scope_configured: bool = Field(default=False)


class NotifyUserAlarm(HlBaseModel, table=True):
    __tablename__ = "notify_user_alarm"
    __table_args__ = (
        UniqueConstraint("user_id", "alarm_id", name="uq_notify_user_alarm"),
    )

    id: Optional[int] = Field(default=None, primary_key=True, sa_type=BigInteger)
    user_id: int = Field(
        foreign_key="app_user.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    alarm_id: int = Field(
        foreign_key="notify_alarm.id", ondelete="CASCADE", sa_type=BigInteger,
    )


class NotifyUserScope(HlBaseModel, table=True):
    """A branch, a ЛУМГ or one line the user follows.

    A branch or a ЛУМГ is stored as itself and turned into lines when read, so
    lines added to it later are followed too. Only physical lines: the others
    have no alarm archive.
    """

    __tablename__ = "notify_user_scope"
    __table_args__ = (
        CheckConstraint(
            "(branch_id IS NOT NULL)::int"
            " + (lumg_id IS NOT NULL)::int"
            " + (line_id IS NOT NULL)::int = 1",
            name="ck_notify_user_scope_single_target",
        ),
        # NULLs are distinct to Postgres, so each of these sees only the rows
        # of its own kind.
        UniqueConstraint("user_id", "branch_id", name="uq_notify_user_scope_branch"),
        UniqueConstraint("user_id", "lumg_id", name="uq_notify_user_scope_lumg"),
        UniqueConstraint("user_id", "line_id", name="uq_notify_user_scope_line"),
        # For the cascade: deleting a line looks its choices up by line alone.
        Index("idx_notify_user_scope_line", "line_id"),
    )

    id: Optional[int] = Field(default=None, primary_key=True, sa_type=BigInteger)
    user_id: int = Field(
        foreign_key="app_user.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    branch_id: Optional[int] = Field(
        default=None, foreign_key="grmu_branch.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    lumg_id: Optional[int] = Field(
        default=None, foreign_key="lumg.id", ondelete="CASCADE", sa_type=BigInteger,
    )
    line_id: Optional[int] = Field(
        default=None, foreign_key="gas_volume_line.id", ondelete="CASCADE",
        sa_type=BigInteger,
    )


# ─── Schemas ──────────────────────────────────────────────────────────────────


class NotifyAlarmCodeIn(SQLModel):
    gas_volume_calc_type_id: int
    start_code: int
    # The end code is always start - 128, so it is derived rather than asked for.
    has_end: bool = True


class NotifyAlarmCodeRead(SQLModel):
    gas_volume_calc_type_id: int
    start_code: int
    end_code: Optional[int] = None


class NotifyAlarmRead(SQLModel):
    id: int
    name_uk: str
    name_ru: str
    description_uk: Optional[str] = None
    description_ru: Optional[str] = None
    default_on: bool
    active: bool
    sort_order: int
    codes: list[NotifyAlarmCodeRead] = []


class NotifyAlarmCreate(SQLModel):
    name_uk: str = Field(min_length=1, max_length=255)
    name_ru: str = Field(min_length=1, max_length=255)
    description_uk: Optional[str] = Field(default=None, max_length=500)
    description_ru: Optional[str] = Field(default=None, max_length=500)
    default_on: bool = True
    active: bool = True
    # None: after the last one.
    sort_order: Optional[int] = None
    codes: list[NotifyAlarmCodeIn] = []


class NotifyAlarmUpdate(SQLModel):
    """Only the fields that were sent are changed; `codes` replaces them all."""

    name_uk: Optional[str] = Field(default=None, min_length=1, max_length=255)
    name_ru: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description_uk: Optional[str] = Field(default=None, max_length=500)
    description_ru: Optional[str] = Field(default=None, max_length=500)
    default_on: Optional[bool] = None
    active: Optional[bool] = None
    sort_order: Optional[int] = None
    codes: Optional[list[NotifyAlarmCodeIn]] = None


class NotifyScope(SQLModel):
    """The user's choice of lines as it was made, not yet turned into lines."""

    branch_ids: list[int] = []
    lumg_ids: list[int] = []
    line_ids: list[int] = []


class NotifySettingsRead(SQLModel):
    alarms_configured: bool
    scope_configured: bool
    # What is in effect: the choice, or the defaults if none was ever saved.
    # Active alarms only.
    alarm_ids: list[int]
    scope: NotifyScope
