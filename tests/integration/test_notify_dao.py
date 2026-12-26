"""Alarm notifications: constraints, the preset, users' choices and events.

The test schema is built from the models, so the preset is empty here; the
migration's own literals are checked in TestSeed without a database.
"""
import asyncio
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from backend.db.dao.custom_exceptions import DatabaseIntegrityError
from backend.db.dao.notify_dao import NotifyDao
from backend.db.dao.sys_archive_dao import SysArchiveDao
from backend.db.engine import async_session_factory, update_session_factory
from backend.db.models import (
    SYS_ARCHIVE_CONSTRAINT, AppUser, GasVolumeCalc, GasVolumeCalcType, GrmuBranch, HourlyArchive,
    Line, Lumg,
    NotifyAlarm, NotifyAlarmCode, NotifyUserAlarm, NotifyUserScope, NotifyUserSettings,
    SysArchive, SysType,
)
from backend.db.models.notify_model import (
    NotifyAlarmCodeIn, NotifyAlarmCreate, NotifyAlarmUpdate, NotifyScope,
)

MIGRATION = (
    Path(__file__).parents[2]
    / "backend/db/alembic/versions/d4f8a2c6e0b3_notify_alarm_tables.py"
)
T0 = datetime(2026, 12, 21, 10)


async def dao_call(method, *args, **kwargs):
    async with async_session_factory() as session:
        return await getattr(NotifyDao(session), method)(*args, **kwargs)


async def save(*rows):
    async with async_session_factory() as session:
        session.add_all(rows)
        await session.commit()
        return [getattr(r, "id", None) for r in rows]


async def count(model) -> int:
    async with async_session_factory() as session:
        return await session.scalar(select(func.count()).select_from(model))


def codes(calc_type, *starts, has_end=True):
    return [NotifyAlarmCodeIn(gas_volume_calc_type_id=calc_type, start_code=s, has_end=has_end)
            for s in starts]


async def alarm(name, code_list=(), **kwargs):
    return await dao_call("create_alarm", NotifyAlarmCreate(
        name_uk=name, name_ru=name, codes=list(code_list), **kwargs))


@pytest_asyncio.fixture
async def user(clean_db) -> int:
    return (await save(AppUser(username="phone")))[0]


@pytest_asyncio.fixture
async def topology(seed_two_branches) -> dict:
    """Branch 1's calculator is a Флоутек (33), branch 2's a ФлоІнек (9)."""
    ids = seed_two_branches
    types = await save(GasVolumeCalcType(type_id=33, type_name="Флоутек"),
                       GasVolumeCalcType(type_id=9, type_name="ФлоІнек"))
    async with async_session_factory() as session:
        (await session.get(GasVolumeCalc, ids["calc1"])).type_id = types[0]
        (await session.get(GasVolumeCalc, ids["calc2"])).type_id = types[1]
        await session.commit()
    return ids


def event(line_id, code, minutes=0, created_at=None):
    row = dict(line_id=line_id, sys_type_id=code, period=T0 + timedelta(minutes=minutes), volume=0)
    return SysArchive(**row, **({"created_at": created_at} if created_at else {}))


async def events(line_ids=None, alarm_ids=None, since=T0, until=T0 + timedelta(hours=1), **kw):
    return await dao_call("get_events", line_ids, alarm_ids, since, until, **kw)


class TestPreset:
    async def test_create_reads_back_with_end_codes(self, clean_db):
        made = await alarm("A", codes(33, 384, 128) + codes(9, 204, has_end=False))
        assert [(c.gas_volume_calc_type_id, c.start_code, c.end_code) for c in made.codes] == [
            (9, 204, None), (33, 128, 0), (33, 384, 256)]
        assert (made.active, made.default_on, made.sort_order) == (True, True, 1)
        assert (await alarm("B")).sort_order == 2
        assert [a.name_uk for a in await dao_call("list_alarms")] == ["A", "B"]

    async def test_one_code_means_one_alarm_per_calculator_type(self, clean_db):
        await alarm("A", codes(33, 151))
        with pytest.raises(DatabaseIntegrityError):
            await alarm("B", codes(33, 151))
        assert len(await dao_call("list_alarms")) == 1
        # The same number on another type is another event.
        await alarm("C", codes(9, 151))

    async def test_code_cannot_both_start_and_end(self, clean_db):
        await alarm("A", codes(9, 376))
        with pytest.raises(DatabaseIntegrityError):
            await alarm("B", codes(9, 248))
        assert len(await dao_call("list_alarms")) == 1

    async def test_end_code_is_checked_by_the_database(self, clean_db):
        made = await alarm("A")
        with pytest.raises(IntegrityError):
            await save(NotifyAlarmCode(
                alarm_id=made.id, gas_volume_calc_type_id=33, start_code=151, end_code=24))

    async def test_update_changes_only_what_was_sent(self, clean_db):
        a = await alarm("A", codes(33, 151, 153))
        got = await dao_call("update_alarm", a.id, NotifyAlarmUpdate(active=False))
        assert (got.name_uk, got.active, len(got.codes)) == ("A", False, 2)
        got = await dao_call("update_alarm", a.id, NotifyAlarmUpdate(codes=codes(33, 153, 170)))
        assert [c.start_code for c in got.codes] == [153, 170]
        assert (await dao_call("get_alarm", a.id)) == got
        assert await dao_call("list_alarms", active_only=True) == []
        assert await dao_call("update_alarm", 999, NotifyAlarmUpdate(active=False)) is None

    async def test_refused_update_changes_nothing(self, clean_db):
        await alarm("A", codes(33, 151))
        b = await alarm("B", codes(33, 153))
        with pytest.raises(DatabaseIntegrityError):
            await dao_call("update_alarm", b.id,
                           NotifyAlarmUpdate(name_uk="X", codes=codes(33, 151)))
        assert await dao_call("get_alarm", b.id) == b

    async def test_delete_takes_codes_and_choices(self, user):
        a = await alarm("A", codes(33, 151))
        await dao_call("replace_settings", user, [a.id])
        assert await dao_call("delete_alarm", a.id) is True
        assert await dao_call("delete_alarm", a.id) is False
        assert (await count(NotifyAlarmCode), await count(NotifyUserAlarm)) == (0, 0)


class TestSettings:
    async def test_never_configured_gets_defaults_and_no_lines(self, user):
        on = await alarm("on")
        await alarm("not default", default_on=False)
        await alarm("switched off", active=False)
        got = await dao_call("get_settings", user)
        assert (got.alarms_configured, got.scope_configured) == (False, False)
        assert got.alarm_ids == [on.id]
        assert got.scope == NotifyScope()

    async def test_choosing_nothing_is_a_choice(self, user):
        await alarm("on")
        got = await dao_call("replace_settings", user, [], NotifyScope())
        assert (got.alarms_configured, got.scope_configured) == (True, True)
        assert got.alarm_ids == []

    async def test_halves_are_saved_apart(self, user, topology):
        first = await alarm("A")
        scope = NotifyScope(branch_ids=[topology["branch1"]])
        got = await dao_call("replace_settings", user, scope=scope)
        assert (got.alarms_configured, got.scope_configured) == (False, True)
        # Still on the defaults, so a new default alarm reaches this user.
        second = await alarm("B")
        got = await dao_call("get_settings", user)
        assert got.alarm_ids == [first.id, second.id]
        got = await dao_call("replace_settings", user, [second.id])
        assert (got.alarm_ids, got.scope) == ([second.id], scope)

    async def test_switched_off_alarm_survives_a_save(self, user):
        a, b = await alarm("A"), await alarm("B")
        await dao_call("replace_settings", user, [a.id, b.id])
        await dao_call("update_alarm", a.id, NotifyAlarmUpdate(active=False))
        assert (await dao_call("get_settings", user)).alarm_ids == [b.id]
        await dao_call("replace_settings", user, [])
        await dao_call("update_alarm", a.id, NotifyAlarmUpdate(active=True))
        assert (await dao_call("get_settings", user)).alarm_ids == [a.id]

    async def test_bad_id_leaves_the_old_choice(self, user, topology):
        a = await alarm("A")
        scope = NotifyScope(line_ids=[topology["line1"]])
        before = await dao_call("replace_settings", user, [a.id], scope)
        for args in ([999], None), ([], NotifyScope(lumg_ids=[999])):
            with pytest.raises(DatabaseIntegrityError):
                await dao_call("replace_settings", user, *args)
        assert await dao_call("get_settings", user) == before

    async def test_repeated_ids_are_stored_once(self, user, topology):
        got = await dao_call("replace_settings", user, scope=NotifyScope(
            line_ids=[topology["line2"], topology["line1"], topology["line2"]]))
        assert got.scope.line_ids == [topology["line2"], topology["line1"]]

    async def test_deleting_the_user_takes_everything(self, user, topology):
        a = await alarm("A")
        await dao_call("replace_settings", user, [a.id],
                       NotifyScope(line_ids=[topology["line1"]]))
        async with async_session_factory() as session:
            await session.execute(delete(AppUser).where(AppUser.id == user))
            await session.commit()
        for model in (NotifyUserSettings, NotifyUserAlarm, NotifyUserScope):
            assert await count(model) == 0


class TestScope:
    async def test_exactly_one_target(self, user, topology):
        with pytest.raises(IntegrityError):
            await save(NotifyUserScope(user_id=user))
        with pytest.raises(IntegrityError):
            await save(NotifyUserScope(
                user_id=user, branch_id=topology["branch1"], lumg_id=topology["lumg1"]))

    @pytest.mark.parametrize("kind", ["branch", "lumg", "line"])
    async def test_no_duplicates_and_cascade(self, user, topology, kind):
        target = {f"{kind}_id": topology[f"{kind}1"]}
        await save(NotifyUserScope(user_id=user, **target))
        await save(NotifyUserScope(user_id=user, **{f"{kind}_id": topology[f"{kind}2"]}))
        with pytest.raises(IntegrityError):
            await save(NotifyUserScope(user_id=user, **target))
        table = {"branch": GrmuBranch, "lumg": Lumg, "line": Line}[kind]
        async with async_session_factory() as session:
            await session.execute(delete(table).where(table.id == topology[f"{kind}1"]))
            await session.commit()
        assert await count(NotifyUserScope) == 1

    @pytest.mark.parametrize("kind", ["branch", "lumg", "line"])
    async def test_resolves_at_read_time(self, user, topology, kind):
        await dao_call("replace_settings", user,
                       scope=NotifyScope(**{f"{kind}_ids": [topology[f"{kind}1"]]}))
        assert await dao_call("resolve_line_ids", user, None) == [topology["line1"]]
        added = (await save(
            Line(line=9, name="new", meter=False, gas_volume_calc_id=topology["calc1"])))[0]
        expected = [topology["line1"]] + ([added] if kind != "line" else [])
        assert await dao_call("resolve_line_ids", user, None) == expected

    async def test_only_allowed_lines(self, user, topology):
        await dao_call("replace_settings", user, scope=NotifyScope(
            branch_ids=[topology["branch1"], topology["branch2"]], line_ids=[topology["line1"]]))
        both = sorted([topology["line1"], topology["line2"]])
        assert await dao_call("resolve_line_ids", user, None) == both
        assert await dao_call("resolve_line_ids", user, []) == []
        assert await dao_call("resolve_line_ids", user, [topology["line2"]]) == [topology["line2"]]
        # Another user has chosen nothing.
        assert await dao_call("resolve_line_ids", user + 1, None) == []


class TestEvents:
    async def test_code_is_read_by_calculator_type(self, topology):
        pressure = await alarm("P", codes(33, 151))
        constant = await alarm("const", codes(9, 151))
        await save(event(topology["line1"], 151), event(topology["line2"], 151),
                   event(topology["line1"], 130))
        got = {e.line_id: e.alarm_id for e in await events()}
        assert got == {topology["line1"]: pressure.id, topology["line2"]: constant.id}

    async def test_sensor_failure_end_has_a_zero_low_byte(self, topology):
        await alarm("sensor", codes(33, 384, 128))
        await save(
            SysType(sys_type_id=384, gas_volume_calc_type_id=33, sys_name="T failed"),
            event(topology["line1"], 384), event(topology["line1"], 256, 5),
            event(topology["line1"], 0, 7))
        start, end, end_only = await events()
        assert (start.is_start, start.start_code, start.name) == (True, 384, "T failed")
        assert (end.is_start, end.start_code, end.sys_type_id) == (False, 384, 256)
        # An end carries the name of its start, for when that is out of the window.
        assert end.start_name == "T failed"
        assert (end_only.start_code, end_only.name) == (128, "sensor (код 0)")

    async def test_code_without_an_end(self, topology):
        await alarm("A", codes(33, 204, has_end=False))
        await save(event(topology["line1"], 204), event(topology["line1"], 76, 1))
        (got,) = await events()
        assert (got.sys_type_id, got.has_end) == (204, False)

    async def test_none_is_all_and_empty_is_nothing(self, topology):
        a = await alarm("A", codes(33, 151))
        b = await alarm("B", codes(33, 153))
        await alarm("off", codes(33, 170), active=False)
        await save(*(event(topology["line1"], c) for c in (151, 153, 170)))
        assert {e.alarm_id for e in await events()} == {a.id, b.id}
        assert await events(line_ids=[]) == []
        assert await events(alarm_ids=[]) == []
        assert await events(line_ids=[topology["line2"]]) == []
        assert [e.alarm_id for e in await events([topology["line1"]], [b.id])] == [b.id]

    async def test_window_and_order(self, topology):
        await alarm("A", codes(33, 151))
        line = topology["line1"]
        await save(event(line, 23, 60), event(line, 151, 0), event(line, 151, -1),
                   event(line, 23, 61))
        got = await events()
        assert [(e.sys_type_id, e.period) for e in got] == [
            (151, T0), (23, T0 + timedelta(hours=1))]

    async def test_new_means_imported_since_and_still_in_the_window(self, topology):
        await alarm("A", codes(33, 151))
        line, since = topology["line1"], datetime(2026, 12, 21, 9)
        later = since + timedelta(microseconds=1)
        await save(event(line, 151, 0, created_at=since),
                   event(line, 151, 1, created_at=later),
                   # A backfill: imported now, happened long ago.
                   event(line, 151, -60 * 24 * 30, created_at=later))
        got = await events(created_after=since)
        assert [e.period for e in got] == [T0 + timedelta(minutes=1)]

    async def test_new_also_means_the_window_only_now_reached_it(self, topology):
        """A device an hour ahead: imported before the last check, but then
        still beyond the window."""
        await alarm("A", codes(33, 151))
        line, since = topology["line1"], datetime(2026, 12, 21, 9)
        old, new = since - timedelta(minutes=5), since + timedelta(minutes=5)
        await save(event(line, 151, 10, created_at=old), event(line, 151, 20, created_at=new),
                   event(line, 151, 40, created_at=old), event(line, 151, 90, created_at=old),
                   event(line, 151, -1, created_at=new))
        reached = T0 + timedelta(minutes=30)

        def minutes(rows):
            return [(e.period - T0) / timedelta(minutes=1) for e in rows]
        assert minutes(await events(created_after=since)) == [20]
        assert minutes(await events(created_after=since, or_period_after=reached)) == [20, 40]
        # Strictly later: the event at the old edge was in the old window.
        assert minutes(await events(
            created_after=since, or_period_after=T0 + timedelta(minutes=40))) == [20]
        with pytest.raises(ValueError):
            await events(or_period_after=reached)

    async def test_line_names(self, topology):
        got = await dao_call("get_line_names", [topology["line1"]])
        line = got[topology["line1"]]
        assert (line.line_name, line.calc_name, line.lumg_name, line.branch_name) == (
            "l1", "a10", "LUMG1", "Філія 1")
        assert len(await dao_call("get_line_names", None)) == 2
        assert await dao_call("get_line_names", []) == {}


def hour(line_id, hours_ago, created_at):
    return HourlyArchive(
        line_id=line_id, period=T0 - timedelta(hours=hours_ago), created_at=created_at,
        volume=1, w_volume_dp=0, pressure=1, temperature=1, density=0.7)


class TestLastData:
    async def test_hours_decide_and_events_stand_in(self, topology):
        hours, only_events = topology["line1"], topology["line2"]
        empty = (await save(
            Line(line=9, name="empty", meter=False, gas_volume_calc_id=topology["calc1"])))[0]
        at = datetime(2026, 12, 21, 8, 30)
        await save(
            hour(hours, -5, at),                                     # beyond `until`
            hour(hours, 1, at),
            hour(hours, 2, at - timedelta(minutes=10)),
            hour(hours, 3, at - timedelta(minutes=10, seconds=1)),   # an earlier import
            hour(hours, 4, at + timedelta(minutes=2)),               # a gap it filled
            hour(hours, 24 * 3 + 1, at),                             # beyond look_back
            event(hours, 151, 0, created_at=at),
            event(only_events, 151, -7, created_at=at),
            event(only_events, 2, -7, created_at=at + timedelta(seconds=1)),
            event(only_events, 151, -9, created_at=at),
        )
        got = await dao_call("get_last_data", None, T0)
        assert set(got) == {hours, only_events}
        line = got[hours]
        assert (line.last_period, line.created_at, line.first_period, line.hourly) == (
            T0 - timedelta(hours=1), at, T0 - timedelta(hours=4), True)
        line = got[only_events]
        assert (line.last_period, line.created_at, line.first_period, line.hourly) == (
            T0 - timedelta(minutes=7), at + timedelta(seconds=1), T0 - timedelta(minutes=9), False)
        assert await dao_call("get_last_data", [], T0) == {}
        assert set(await dao_call("get_last_data", [hours, empty], T0)) == {hours}
        got = await dao_call("get_last_data", [hours], T0, timedelta(days=10))
        assert got[hours].first_period == T0 - timedelta(hours=73)


class TestCheckMoment:
    async def test_import_still_running_is_not_skipped(self, topology):
        """A row is stamped when its transaction begins and seen only when it
        commits. A check in between must not move past it."""
        await alarm("A", codes(33, 151))
        async with update_session_factory() as importing:
            began = await importing.scalar(text("SELECT now()::timestamp"))  # it begins
            await asyncio.sleep(1.2)
            moment = await dao_call("get_check_moment")
            assert moment < began
            assert await events(created_after=moment) == []
            await SysArchiveDao(importing).bulk_upsert_via_copy(
                [dict(line_id=topology["line1"], sys_type_id=151, period=T0, volume=0.0)],
                SYS_ARCHIVE_CONSTRAINT)
        assert [e.created_at for e in await events(created_after=moment)] == [began]
        # Committed: the next moment passes it.
        assert await dao_call("get_check_moment") > began

    async def test_import_that_begins_between_two_checks_of_one_transaction(self, clean_db):
        """Postgres remembers its list of transactions until the asking one
        ends."""
        async with async_session_factory() as session:
            await NotifyDao(session).get_check_moment()
            async with update_session_factory() as importing:
                began = await importing.scalar(text("SELECT now()::timestamp"))
                await asyncio.sleep(1.2)
                assert await NotifyDao(session).get_check_moment() < began

    async def test_other_long_transactions_do_not_hold_it_back(self, clean_db):
        async with async_session_factory() as polling:
            began = await polling.scalar(text("SELECT now()::timestamp"))
            await asyncio.sleep(1.2)
            assert await dao_call("get_check_moment") > began


class TestSeed:
    @pytest.fixture(scope="class")
    def migration(self):
        spec = importlib.util.spec_from_file_location("notify_migration", MIGRATION)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_counts_and_order(self, migration):
        per_alarm = [0] * len(migration.ALARMS)
        for row in migration.code_rows():
            per_alarm[row["alarm_id"] - 1] += 1
        assert list(zip((a[0] for a in migration.ALARMS), per_alarm)) == [
            ("Перепад більше максимуму", 171),
            ("Відмова датчика", 211),
            ("Датчик на константі", 162),
            ("Тиск поза межами", 86),
            ("Температура поза межами", 36),
            ("Аварія УЗ-лічильника", 109),
            ("Витрата більше максимуму", 33),
        ]

    async def test_seed_fits_the_models(self, migration):
        await save(*(NotifyAlarm(name_uk=a[0], name_ru=a[1]) for a in migration.ALARMS))
        await save(*(NotifyAlarmCode(**row) for row in migration.code_rows()))
        pairs = {(r["gas_volume_calc_type_id"], r["start_code"]) for r in migration.code_rows()}
        assert len(pairs) == await count(NotifyAlarmCode) == 808
        ends = {(r["gas_volume_calc_type_id"], r["end_code"]) for r in migration.code_rows()}
        assert not pairs & ends
        assert 43 not in {calc_type for calc_type, _ in pairs}

    async def test_seeded_codes_read_as_starts_and_ends(self, migration, topology):
        """The seed's odd codes through get_events, on both calculators."""
        await save(*(NotifyAlarm(name_uk=a[0], name_ru=a[1]) for a in migration.ALARMS))
        await save(*(NotifyAlarmCode(**row) for row in migration.code_rows()))
        floutek, floinek = topology["line1"], topology["line2"]
        await save(*(event(floutek, code, i) for i, code in enumerate((149, 21, 5525, 5397))),
                   *(event(floinek, code, i) for i, code in enumerate(
                       (376, 248, 377, 249, 378, 250, 208, 80))))
        got = await events()
        # A changed calibration (21, 5397) does not end "previous value used".
        assert [(e.sys_type_id, e.is_start, e.has_end) for e in got if e.line_id == floutek] == [
            (149, True, False), (5525, True, False)]
        # 376 begins without bit 7 and 248 ends with it.
        assert [(e.sys_type_id, e.is_start, e.start_code, e.has_end)
                for e in got if e.line_id == floinek] == [
            (376, True, 376, True), (248, False, 376, True),
            (377, True, 377, True), (249, False, 377, True),
            (378, True, 378, False),
            (208, True, 208, True), (80, False, 208, True)]
        # The dictionary has no 208 for this type.
        assert got[-2].name == got[-1].start_name == "Перепад більше максимуму (код 208)"
