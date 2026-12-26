"""Alarm notifications: the preset of alarms and what each user follows

1. `notify_alarm` and `notify_alarm_code`: seven kinds of alarm and the device
   codes that mean them, per type of calculator.
2. `notify_user_settings`, `notify_user_alarm`, `notify_user_scope`: the
   alarms and the lines a user chose. No row in the first = never chose.

The preset is seeded from the literals below, not from `sys_type`: on a new
installation the dictionaries are loaded only after the migrations. Codes come
from SYSNAME.json of 25.12.2026, limited to pressure, temperature, differential
pressure, flow and ultrasonic meters. Type 43 (КПЛГ) is left out on purpose. The
admin edits the preset from then on.

downgrade() drops the five tables with the preset's edits and users' choices.

Revision ID: d4f8a2c6e0b3
Revises: c1d5e9a3f7b2
Create Date: 2026-12-25
"""
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "d4f8a2c6e0b3"
down_revision = "c1d5e9a3f7b2"
branch_labels = None
depends_on = None

# name uk, name ru, description uk, description ru,
# [(calculator types, start codes)]. The end code is start - 128, also where
# the low byte of the start is 128 and that of the end is 0, and where the start
# is 376 and the end 248. The exceptions are in NO_END.
ALARMS = [
    (
        "Перепад більше максимуму",
        "Перепад больше максимума",
        "dP вище верхньої межі датчика",
        "dP выше верхнего предела датчика",
        [
            ((9, 49, 61), (175, 208)),
            ((29, 33, 47, 56, 59), (
                134, 150, 167, 671, 696, 698, 927, 952, 954, 1183, 1208, 1210, 2975, 3000,
                3002, 3487, 3512, 3514, 3999, 4024, 4026, 6559, 6584, 6586, 6815, 6840, 6842,
                7071, 7096, 7098, 7327, 7352, 7354,
            )),
        ],
    ),
    (
        "Відмова датчика",
        "Отказ датчика",
        "Тиск, температура або перепад не вимірюються",
        "Давление, температура или перепад не измеряются",
        [
            ((9, 49, 61), (384, 640, 896, 1152, 1664, 1920, 2176)),
            ((29, 47, 56, 59), (
                128, 149, 158, 384, 405, 414, 640, 661, 670, 896, 917, 926, 1152, 1173, 1182,
                2944, 2965, 2974, 3456, 3486, 3712, 3742, 3968, 3998, 4224, 4254, 6528, 6558,
                6784, 6814, 7040, 7070, 7296, 7326, 10112, 10142,
            )),
            ((33,), (
                128, 149, 158, 384, 405, 414, 640, 661, 670, 896, 917, 926, 1152, 1173, 1182,
                2944, 2965, 2974, 3456, 3477, 3486, 3712, 3733, 3742, 3968, 3989, 3998, 4224,
                4245, 4254, 5525, 6528, 6549, 6558, 6784, 6805, 6814, 7040, 7061, 7070, 7296,
                7317, 7326, 10112, 10133, 10142,
            )),
        ],
    ),
    (
        "Датчик на константі",
        "Датчик на константе",
        "Замість вимірювання підставлено стале значення",
        "Вместо измерения подставлено постоянное значение",
        [
            ((9, 49, 61), (151, 160, 161, 162)),
            ((29, 33, 47, 56, 59), (
                131, 132, 387, 388, 643, 644, 899, 900, 1155, 1156, 2947, 2948, 3459, 3460,
                3715, 3716, 3971, 3972, 4227, 4228, 6531, 6532, 6787, 6788, 7043, 7044, 7299,
                7300, 10115, 10116,
            )),
        ],
    ),
    (
        "Тиск поза межами",
        "Давление вне пределов",
        "Вище максимуму або нижче мінімуму",
        "Выше максимума или ниже минимума",
        [
            ((9, 49, 61), (171, 172)),
            ((29, 33, 47, 56, 59), (
                151, 153, 156, 159, 160, 170, 183, 184, 185, 186, 3743, 3744, 3767, 3768,
                3769, 3770,
            )),
        ],
    ),
    (
        "Температура поза межами",
        "Температура вне пределов",
        "Вище максимуму або нижче мінімуму",
        "Выше максимума или ниже минимума",
        [
            ((9, 49, 61), (173, 174)),
            ((29, 33, 47, 56, 59), (415, 416, 439, 440, 441, 442)),
        ],
    ),
    (
        "Аварія УЗ-лічильника",
        "Авария УЗ-счётчика",
        "Ультразвуковий лічильник повідомив про помилку",
        "Ультразвуковой счётчик сообщил об ошибке",
        [
            ((9, 49, 61), (
                163, 193, 204, 376, 377, 378, 379, 380, 381, 385, 386, 394, 398, 402, 404,
                407, 413, 414, 415,
            )),
            ((29, 47, 56, 59), (450, 1218, 1986, 2754, 3010, 3266, 3522, 3778, 13250, 18370)),
            ((33,), (
                450, 1218, 1986, 2754, 3010, 3266, 3522, 3778, 13250, 13506, 13762, 18370,
            )),
        ],
    ),
    (
        "Витрата більше максимуму",
        "Расход больше максимума",
        "Витрата вище верхньої межі лічильника",
        "Расход выше верхнего предела счётчика",
        [
            ((9, 49, 61), (179,)),
            ((29, 33, 47, 56, 59), (706, 1474, 2242, 10143, 10168, 10170)),
        ],
    ),
]

# Alarms without an end: over as soon as they begin. For "the sensor did not
# answer, previous value used" the code at start - 128 is a changed calibration,
# not a recovery; for 378-381 there is no such code.
NO_END = [
    ((9, 49, 61), (378, 379, 380, 381)),
    ((29, 47, 56, 59), (149, 405, 661, 917, 1173, 2965)),
    ((33,), (
        149, 405, 661, 917, 1173, 2965, 3477, 3733, 3989, 4245, 5525, 6549, 6805,
        7061, 7317, 10133,
    )),
]


def code_rows() -> list[dict]:
    """The seed's codes; alarm_id is the position in ALARMS, from 1."""
    no_end = {(t, start) for types, starts in NO_END for t in types for start in starts}
    return [
        {
            "alarm_id": alarm_id,
            "gas_volume_calc_type_id": calc_type,
            "start_code": start,
            "end_code": None if (calc_type, start) in no_end else start - 128,
        }
        for alarm_id, alarm in enumerate(ALARMS, 1)
        for calc_types, starts in alarm[4]
        for calc_type in calc_types
        for start in starts
    ]


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    ]


def upgrade() -> None:
    alarm = op.create_table(
        "notify_alarm",
        *_timestamps(),
        sa.Column("name_uk", sa.String(length=255), nullable=False),
        sa.Column("name_ru", sa.String(length=255), nullable=False),
        sa.Column("description_uk", sa.String(length=500), nullable=True),
        sa.Column("description_ru", sa.String(length=500), nullable=True),
        sa.Column("default_on", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    code = op.create_table(
        "notify_alarm_code",
        *_timestamps(),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("alarm_id", sa.BigInteger(), nullable=False),
        sa.Column("gas_volume_calc_type_id", sa.BigInteger(), nullable=False),
        sa.Column("start_code", sa.BigInteger(), nullable=False),
        sa.Column("end_code", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["alarm_id"], ["notify_alarm.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "gas_volume_calc_type_id", "start_code", name="uq_notify_alarm_code_type_start"
        ),
        sa.CheckConstraint(
            "end_code IS NULL OR end_code = start_code - 128",
            name="ck_notify_alarm_code_end",
        ),
    )
    op.create_index("idx_notify_alarm_code_alarm", "notify_alarm_code", ["alarm_id"])

    op.create_table(
        "notify_user_settings",
        *_timestamps(),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("alarms_configured", sa.Boolean(), nullable=False),
        sa.Column("scope_configured", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
    )
    op.create_table(
        "notify_user_alarm",
        *_timestamps(),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("alarm_id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["alarm_id"], ["notify_alarm.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("user_id", "alarm_id", name="uq_notify_user_alarm"),
    )
    op.create_table(
        "notify_user_scope",
        *_timestamps(),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("branch_id", sa.BigInteger(), nullable=True),
        sa.Column("lumg_id", sa.BigInteger(), nullable=True),
        sa.Column("line_id", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["branch_id"], ["grmu_branch.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["lumg_id"], ["lumg.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["line_id"], ["gas_volume_line.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "(branch_id IS NOT NULL)::int"
            " + (lumg_id IS NOT NULL)::int"
            " + (line_id IS NOT NULL)::int = 1",
            name="ck_notify_user_scope_single_target",
        ),
        sa.UniqueConstraint("user_id", "branch_id", name="uq_notify_user_scope_branch"),
        sa.UniqueConstraint("user_id", "lumg_id", name="uq_notify_user_scope_lumg"),
        sa.UniqueConstraint("user_id", "line_id", name="uq_notify_user_scope_line"),
    )
    op.create_index("idx_notify_user_scope_line", "notify_user_scope", ["line_id"])

    stamp = {"created_at": datetime.now(), "updated_at": datetime.now()}
    # The table is new, so its sequence hands these rows 1..7 in this order,
    # which is what code_rows() refers to; the ids are checked by the foreign key.
    op.bulk_insert(alarm, [
        {
            "name_uk": name_uk, "name_ru": name_ru,
            "description_uk": description_uk, "description_ru": description_ru,
            "default_on": True, "active": True, "sort_order": order, **stamp,
        }
        for order, (name_uk, name_ru, description_uk, description_ru, _)
        in enumerate(ALARMS, 1)
    ])
    op.bulk_insert(code, [{**row, **stamp} for row in code_rows()])


def downgrade() -> None:
    op.drop_table("notify_user_scope")
    op.drop_table("notify_user_alarm")
    op.drop_table("notify_user_settings")
    op.drop_table("notify_alarm_code")
    op.drop_table("notify_alarm")
