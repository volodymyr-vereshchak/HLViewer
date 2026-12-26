"""Alarm notifications over HTTP: rights, summary, cases, the phone's check.

Data time and import time are set apart: `hours`/`event` say when a thing
happened on the plant's clock, `imported` when the database got it.
"""
import base64
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from backend.db.dao.notify_dao import NotifyDao
from backend.db.engine import async_session_factory
from backend.db.models import (
    GasVolumeCalc, GasVolumeCalcType, HourlyArchive, Line, Lumg, NotifyAlarm, SysArchive, SysType,
)
from backend.db.models.app_user_model import AppUserBranchAccess
from backend.db.models.notify_model import NotifyAlarmCodeIn, NotifyAlarmCreate, NotifyScope
from backend.services import notify_service
from backend.services.alarm_cases import plant_now
from tests.conftest import VIEWER_PASSWORD, VIEWER_USERNAME

H = timedelta(hours=1)
M = timedelta(minutes=1)


async def save(*rows):
    async with async_session_factory() as session:
        session.add_all(rows)
        await session.commit()
        return [r.id for r in rows]


async def imported(*rows, ago=timedelta(0)):
    """Store as one import that ran `ago`, on the database's clock."""
    async with async_session_factory() as session:
        at = (await session.execute(text("SELECT now()::timestamp"))).scalar_one() - ago
        for row in rows:
            row.created_at = at
        session.add_all(rows)
        await session.commit()


async def get(client, path, code=200, **params):
    resp = await client.get(f"/notify/{path}", params=params)
    assert resp.status_code == code, resp.text
    return resp.json()


async def put(client, code=200, **body):
    resp = await client.put("/notify/settings", json=body)
    assert resp.status_code == code, resp.text
    return resp.json()


async def alarm(name, *codes, **kw):
    async with async_session_factory() as session:
        made = await NotifyDao(session).create_alarm(NotifyAlarmCreate(
            name_uk=name, name_ru=name, **kw, codes=[
                NotifyAlarmCodeIn(gas_volume_calc_type_id=t, start_code=c, has_end=e)
                for t, c, e in codes]))
        return made.id


class World:
    """Line 1 is on a Флоутек (33) of branch 1, line 2 on a ФлоІнек (9) of
    branch 2. The newest hour is the one that ended two hours ago."""

    def __init__(self, ids):
        self.__dict__.update(ids)
        self.as_of = plant_now().replace(minute=0, second=0, microsecond=0) - 2 * H

    def hours(self, line, count=1, last=None):
        last = last or self.as_of
        return [HourlyArchive(
            period=last - (i + 1) * H, volume=1.0, w_volume_dp=0.0, pressure=5.0,
            temperature=20.0, density=0.7, line_id=line) for i in range(count)]

    def event(self, line, code, before):
        """An event `before` the as-of time."""
        return SysArchive(line_id=line, sys_type_id=code, volume=0, period=self.as_of - before)


@pytest_asyncio.fixture
async def world(seed_two_branches) -> World:
    ids = dict(seed_two_branches)
    types = await save(GasVolumeCalcType(type_id=33, type_name="Флоутек"),
                       GasVolumeCalcType(type_id=9, type_name="ФлоІнек"))
    async with async_session_factory() as session:
        (await session.get(GasVolumeCalc, ids["calc1"])).type_id = types[0]
        (await session.get(GasVolumeCalc, ids["calc2"])).type_id = types[1]
        await session.commit()
    await save(SysType(sys_type_id=151, gas_volume_calc_type_id=33, sys_name="P > Pmax"),
               SysType(sys_type_id=384, gas_volume_calc_type_id=33, sys_name="T failed"))
    ids["pressure"] = await alarm("Тиск", (33, 151, True), (33, 153, True))
    ids["constant"] = await alarm("Константа", (9, 151, True))
    ids["sensor"] = await alarm("Датчик", (33, 384, True), (33, 128, True))
    ids["single"] = await alarm("УЗ", (33, 204, False))
    return World(ids)


async def follow(client, **scope):
    return await put(client, scope=scope)


def rows(body):
    """{(alarm, line): row}"""
    return {(a["id"], r["line_id"]): r for a in body["alarms"] for r in a["lines"]}


OLD = "2026-12-20T00:00:00"


def forged(*body):
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")


def iso(moment):
    return moment.isoformat()


# ─── Rights ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method,path", [
    ("GET", "settings"), ("PUT", "settings"), ("GET", "summary"), ("GET", "state"),
    ("GET", "cases?line_id=1&alarm_id=1"), ("GET", "alarms"), ("GET", "alarms/1"),
    ("POST", "alarms"), ("PATCH", "alarms/1"),
])
async def test_no_session(anon_client, method, path):
    assert (await anon_client.request(method, f"/notify/{path}")).status_code == 401


class TestForeignBranch:
    @pytest_asyncio.fixture
    async def data(self, world):
        for n, ago in ((1, 3 * H), (2, timedelta(0))):
            line = getattr(world, f"line{n}")
            await imported(*world.hours(line, last=world.as_of if n == 1 else world.as_of + H),
                           world.event(line, 151, 10 * M), ago=ago)
        return world

    @pytest.mark.parametrize("period", ["last", "24h", "3d"])
    async def test_summary(self, scoped_viewer_client, admin_client, data, period):
        got = await get(scoped_viewer_client, "summary", scope="all", period=period)
        assert set(rows(got)) == {(data.pressure, data.line1)}
        # Neither the time of the other branch's data shows, nor its import.
        assert (got["lines_total"], got["as_of"]) == (1, iso(data.as_of))
        assert datetime.fromisoformat(got["update"]["at"]) < plant_now() - 2 * H
        got = await get(admin_client, "summary", scope="all", period="3d")
        assert len(rows(got)) == got["lines_total"] == 2

    async def test_cases(self, scoped_viewer_client, data):
        await get(scoped_viewer_client, "cases", line_id=data.line1, alarm_id=data.pressure)
        foreign = await get(scoped_viewer_client, "cases", 404,
                            line_id=data.line2, alarm_id=data.constant)
        missing = await get(scoped_viewer_client, "cases", 404,
                            line_id=999, alarm_id=data.constant)
        assert foreign == missing

    async def test_a_choice_outlives_the_right_to_it(
        self, scoped_viewer_client, seed_users, data
    ):
        async with async_session_factory() as session:
            await NotifyDao(session).replace_settings(seed_users["viewer"], None, NotifyScope(
                branch_ids=[data.branch1, data.branch2], lumg_ids=[data.lumg2],
                line_ids=[data.line2]))
        got = await get(scoped_viewer_client, "settings")
        assert got["scope"] == {"branch_ids": [data.branch1], "lumg_ids": [], "line_ids": []}
        assert got["lines_total"] == 1
        got = await get(scoped_viewer_client, "state")
        assert [c["line_id"] for c in got["cases"]] == [data.line1]
        assert [ln["line_id"] for ln in got["lines"]] == [data.line1]
        assert set(rows(await get(scoped_viewer_client, "summary"))) == {
            (data.pressure, data.line1)}

    async def test_settings_refuse_it(self, scoped_viewer_client, data):
        await follow(scoped_viewer_client, line_ids=[data.line1])
        for scope in ({"branch_ids": [data.branch2]}, {"lumg_ids": [data.lumg2]},
                      {"line_ids": [data.line1, data.line2]}, {"line_ids": [999]}):
            await put(scoped_viewer_client, 422, scope=scope)
        got = await get(scoped_viewer_client, "settings")
        assert got["scope"]["line_ids"] == [data.line1]

    async def test_no_permitted_lines_is_nothing(self, anon_client, seed_users, data):
        from backend.db.models.grmu_branch_model import GrmuBranch
        [branch] = await save(GrmuBranch(name="Порожня"))
        await save(AppUserBranchAccess(user_id=seed_users["viewer"], branch_id=branch))
        await anon_client.post("/auth/login", json={
            "username": VIEWER_USERNAME, "password": VIEWER_PASSWORD})
        got = await get(anon_client, "summary", scope="all", period="3d")
        assert (got["lines_total"], got["alarms"], got["as_of"]) == (0, [], None)
        await get(anon_client, "cases", 404, line_id=data.line1, alarm_id=data.pressure)
        assert (await get(anon_client, "state"))["cases"] == []


class TestSettings:
    async def test_each_has_their_own(self, viewer_client, admin_client, seed_users, world):
        await put(viewer_client, alarm_ids=[world.sensor], scope={"line_ids": [world.line1]})
        await put(admin_client, scope={"branch_ids": [world.branch2]})
        got = await get(viewer_client, "settings")
        assert (got["alarm_ids"], got["scope"]["line_ids"]) == ([world.sensor], [world.line1])
        got = await get(admin_client, "settings")
        assert (got["alarms_configured"], got["scope_configured"]) == (False, True)
        assert len(got["alarm_ids"]) == len(got["alarms"]) == 4
        assert got["scope"]["branch_ids"] == [world.branch2]
        # Naming somebody else is refused, not ignored.
        await put(viewer_client, 422, user_id=seed_users["admin"], alarm_ids=[])

    async def test_bad_values(self, viewer_client, admin_client, world):
        async with async_session_factory() as session:
            (await session.get(NotifyAlarm, world.single)).active = False
            await session.commit()
        for client in (viewer_client, admin_client):
            for body in ({"alarm_ids": [999]}, {"alarm_ids": [world.single]},
                         {"alarm_ids": [2 ** 70]}, {"scope": {"line_ids": [999]}},
                         {"scope": {"branch_ids": [999]}}, {"scope": {"lines": [1]}}):
                await put(client, 422, **body)
        got = await get(viewer_client, "settings")
        assert not got["alarms_configured"] and not got["scope_configured"]
        assert world.single not in [a["id"] for a in got["alarms"]]


class TestPreset:
    async def test_admin_only(self, viewer_client, world):
        for method, path in (("GET", ""), ("GET", "/1"), ("POST", ""), ("PATCH", "/1")):
            resp = await viewer_client.request(method, f"/notify/alarms{path}", json={})
            assert resp.status_code == 403
        assert "codes" not in (await get(viewer_client, "settings"))["alarms"][0]

    async def test_crud(self, admin_client, world):
        url = "/notify/alarms"
        code = {"gas_volume_calc_type_id": 9, "start_code": 179}
        resp = await admin_client.post(url, json={
            "name_uk": " Витрата ", "name_ru": "Расход", "codes": [code]})
        assert resp.status_code == 201
        made = resp.json()
        assert made["name_uk"] == "Витрата" and made["codes"][0]["end_code"] == 51
        assert len(await get(admin_client, "alarms")) == 5
        one = f"{url}/{made['id']}"
        resp = await admin_client.patch(one, json={"active": False, "description_uk": None})
        assert resp.json()["active"] is False and len(resp.json()["codes"]) == 1
        for body in ({"name_uk": None}, {"name_uk": "  "}, {"sort_order": 2 ** 40},
                     {"codes": [{**code, "start_code": 5}]}):
            assert (await admin_client.patch(one, json=body)).status_code == 422
        for start in (151, 279):            # taken; ends in the start of another
            resp = await admin_client.patch(
                one, json={"codes": [{**code, "start_code": start}]})
            assert resp.status_code == 409 and "код" in resp.json()["detail"].lower()
        # Switched off, never deleted: users' choices of it would go along.
        assert (await admin_client.delete(one)).status_code == 405
        await get(admin_client, f"alarms/{made['id']}")
        await get(admin_client, "alarms/999", 404)
        resp = await admin_client.patch(f"{url}/999", json={"active": True})
        assert resp.status_code == 404


# ─── Summary and cases ────────────────────────────────────────────────────────


class TestSummary:
    async def test_one_code_two_calculators(self, viewer_client, world):
        await imported(*world.hours(world.line1), *world.hours(world.line2),
                       world.event(world.line1, 151, H), world.event(world.line2, 151, H))
        got = await get(viewer_client, "summary", scope="all")
        assert set(rows(got)) == {
            (world.pressure, world.line1), (world.constant, world.line2)}

    async def test_a_row(self, viewer_client, world):
        await follow(viewer_client, lumg_ids=[world.lumg1])
        e, line = world.event, world.line1
        await imported(*world.hours(line, 6), e(line, 384, 5 * H), e(line, 256, 4 * H),
                       e(line, 128, 4.5 * H), e(line, 0, 3 * H), e(line, 151, 30 * M),
                       e(line, 204, 2 * H))
        got = await get(viewer_client, "summary")
        assert [a["id"] for a in got["alarms"]] == [world.pressure, world.single, world.sensor]
        row = rows(got)[world.sensor, line]
        # 5h-4h and 4.5h-3h before: two hours, not two and a half.
        assert (row["count"], row["total_s"], row["ongoing"]) == (2, 7200, False)
        assert row["first_start"] == iso(world.as_of - 5 * H)
        assert row["last_end"] == iso(world.as_of - 3 * H)
        assert (row["line_name"], row["calc_name"], row["lumg_name"], row["branch_name"]) == (
            "l1", "a10", "LUMG1", "Філія 1")
        row = rows(got)[world.pressure, line]
        assert (row["ongoing"], row["last_end"], row["total_s"]) == (True, None, 1800)
        assert rows(got)[world.single, line]["total_s"] is None
        assert (got["lines_total"], got["lines_with_alarms"], got["lines_ongoing"]) == (1, 1, 1)
        assert got["update"]["hours_from"] == iso(world.as_of - 6 * H)
        assert got["update"]["hours_to"] == got["as_of"] == iso(world.as_of)

    async def test_ongoing_stops_at_the_lines_own_data(self, viewer_client, world):
        lag = world.as_of - 3 * H
        await imported(*world.hours(world.line1, last=lag), *world.hours(world.line2),
                       world.event(world.line1, 151, 5 * H))
        row = rows(await get(viewer_client, "summary", scope="all"))[world.pressure, world.line1]
        assert (row["total_s"], row["data_until"]) == (7200, iso(lag))

    async def test_unclosed_is_looked_for_three_days(self, viewer_client, world):
        line = world.line1
        await imported(*world.hours(line), world.event(line, 151, 71 * H),
                       world.event(line, 153, 73 * H), world.event(line, 384, 73 * H),
                       world.event(line, 256, 70 * H), ago=2 * H)
        got = rows(await get(viewer_client, "summary", scope="all", period="3d"))
        assert (got[world.pressure, line]["count"], got[world.pressure, line]["ongoing"]) == (
            1, True)
        early = got[world.sensor, line]
        assert (early["before_window"], early["first_start"], early["total_s"]) == (
            True, None, 2 * 3600)
        # The other periods show it as well: it is still going on.
        for period in ("24h", "last"):
            assert (world.pressure, line) in rows(
                await get(viewer_client, "summary", scope="all", period=period))

    async def test_lagging_data_still_have_a_summary(self, viewer_client, world):
        world.as_of -= timedelta(days=40)
        await imported(*world.hours(world.line1), world.event(world.line1, 151, 71 * H))
        got = await get(viewer_client, "summary", scope="all")
        assert got["as_of"] == iso(world.as_of)
        assert rows(got)[world.pressure, world.line1]["total_s"] == 71 * 3600

    async def test_a_runaway_clock_does_not_move_the_anchor(self, viewer_client, world):
        await imported(*world.hours(world.line1), world.event(world.line1, 151, H),
                       *world.hours(world.line2, last=datetime(2099, 1, 1)))
        got = await get(viewer_client, "summary", scope="all")
        assert (got["as_of"], len(got["alarms"])) == (iso(world.as_of), 1)

    async def test_last_update(self, viewer_client, world):
        """An hour ago: hour -2, an alarm began and ended. Now: hour -1."""
        line, e = world.line1, world.event
        await imported(*world.hours(line, last=world.as_of - H),
                       e(line, 151, 90 * M), e(line, 23, 80 * M), e(line, 384, 70 * M), ago=H)
        await imported(*world.hours(line), e(line, 256, 30 * M))
        got = await get(viewer_client, "summary", scope="all")
        # The finished one is history; the one that ended in this update is not.
        assert set(rows(got)) == {(world.sensor, line)}
        assert (got["period_from"], got["period_to"]) == (iso(world.as_of - H), iso(world.as_of))
        at = datetime.fromisoformat(got["update"]["at"])
        assert abs(at - plant_now()) < 2 * M
        got = await get(viewer_client, "summary", scope="all", period="24h")
        assert len(rows(got)) == 2

    async def test_branches_import_at_different_minutes(self, admin_client, world):
        e = world.event
        await imported(*world.hours(world.line1), e(world.line1, 151, 30 * M),
                       e(world.line1, 23, 20 * M), ago=25 * M)
        await imported(*world.hours(world.line2))
        # An import that brought the other branch nothing blanks nothing.
        for scope in ({"branch_ids": [world.branch1]},
                      {"branch_ids": [world.branch1, world.branch2]}):
            await follow(admin_client, **scope)
            assert set(rows(await get(admin_client, "summary"))) == {
                (world.pressure, world.line1)}

    async def test_the_import_of_an_hour_before_is_not_the_last(self, admin_client, world):
        """45 minutes between two branches: over the spread."""
        await imported(*world.hours(world.line1), world.event(world.line1, 151, 30 * M),
                       world.event(world.line1, 23, 20 * M), ago=45 * M)
        await imported(*world.hours(world.line2))
        assert rows(await get(admin_client, "summary", scope="all")) == {}
        assert len(rows(await get(admin_client, "summary", scope="all", period="24h"))) == 1

    @pytest.mark.parametrize("alone", [True, False])
    async def test_hours_stopped_but_events_go_on(self, admin_client, world, alone):
        """Five days without hours; the alarm began yesterday."""
        line, e = world.line1, world.event
        await imported(*world.hours(line, last=world.as_of - timedelta(days=5)),
                       e(line, 384, 120 * H), ago=timedelta(days=5))
        if not alone:
            await imported(*world.hours(world.line2))
        await imported(e(line, 151, 20 * H), e(line, 999, 30 * M))
        await follow(admin_client, line_ids=[line] if alone else [line, world.line2])
        newest = iso(world.as_of - 30 * M)
        for period in ("last", "3d"):
            got = await get(admin_client, "summary", period=period)
            assert set(rows(got)) == {(world.pressure, line)}
            row = rows(got)[world.pressure, line]
            assert (row["ongoing"], row["data_until"], row["total_s"]) == (
                True, newest, int(19.5 * 3600))
            assert got["as_of"] == (newest if alone else iso(world.as_of))
        assert [c["code"] for c in (await get(admin_client, "state"))["cases"]] == [151]

    async def test_data_reach_to_an_event_of_any_code(self, admin_client, world):
        """The same for the summary, the cases and the phone, whichever alarm
        was asked for; 999 is none of the preset."""
        w, line = world, world.line1
        await imported(*w.hours(w.line2), *w.hours(line, last=w.as_of - H),
                       w.event(line, 151, 3 * H), w.event(line, 999, 30 * M))
        await follow(admin_client, line_ids=[line, w.line2])
        row = rows(await get(admin_client, "summary"))[w.pressure, line]
        own = await get(admin_client, "cases", line_id=line, alarm_id=w.pressure)
        [case] = (await get(admin_client, "state"))["cases"]
        assert row["total_s"] == own["total_s"] == case["duration_s"] == 9000
        assert row["data_until"] == own["data_until"] == iso(w.as_of - 30 * M)

    async def test_a_first_import_that_commits_between_two_reads(
        self, admin_client, world, monkeypatch
    ):
        """The events of the line are seen, the reach of its data was not."""
        w, line = world, world.line1
        await imported(*w.hours(w.line2), w.event(line, 151, 3 * H))
        await follow(admin_client, line_ids=[line, w.line2])
        real = NotifyDao.get_last_data

        async def before(self, *args, **kw):
            return {i: d for i, d in (await real(self, *args, **kw)).items() if i != line}
        monkeypatch.setattr(NotifyDao, "get_last_data", before)
        row = rows(await get(admin_client, "summary", period="3d"))[w.pressure, line]
        own = await get(admin_client, "cases", line_id=line, alarm_id=w.pressure, period="3d")
        [case] = [c for c in (await get(admin_client, "state"))["cases"] if c["code"] == 151]
        assert row["ongoing"] and row["data_until"] == own["data_until"] == case["start"]
        assert row["total_s"] == own["total_s"] == case["duration_s"] == 0

    async def test_a_dead_line_does_not_widen_anything(self, admin_client, world):
        """Its old archive arrives now: that is not the last update's time."""
        await imported(*world.hours(world.line1), world.event(world.line1, 151, H), ago=H)
        await imported(*world.hours(world.line2, 5, last=world.as_of - timedelta(days=700)))
        got = await get(admin_client, "summary", scope="all")
        assert (got["as_of"], got["period_from"]) == (iso(world.as_of), iso(world.as_of - H))
        assert abs(datetime.fromisoformat(got["update"]["at"]) - (plant_now() - H)) < 2 * M

    async def test_nothing_chosen(self, viewer_client, world):
        await imported(*world.hours(world.line1), world.event(world.line1, 151, H))
        got = await get(viewer_client, "summary")
        assert (got["lines_total"], got["alarms"], got["update"]) == (0, [], None)


async def test_cases_are_paged(viewer_client, world):
    line, e = world.line1, world.event
    flaps = [e(line, code, before * M) for i in range(60)
             for code, before in ((153, 600 - 5 * i), (25, 598 - 5 * i))]
    await imported(*world.hours(line, 12), *flaps, e(line, 151, 700 * M))
    [row] = rows(await get(viewer_client, "summary", scope="all")).values()
    assert (row["count"], row["ongoing"], row["total_s"]) == (61, True, 700 * 60)
    ask = dict(line_id=line, alarm_id=world.pressure, scope="all")
    first = await get(viewer_client, "cases", **ask)
    rest = await get(viewer_client, "cases", **ask, skip=50)
    assert (first["total"], len(first["items"]), len(rest["items"])) == (61, 50, 11)
    assert (first["count"], first["total_s"], first["longest_s"]) == (61, 42000, 42000)
    assert first["items"][0] | {"key": ""} == {
        "key": "", "code": 151, "name": "P > Pmax", "start": iso(world.as_of - 700 * M),
        "before_window": False, "end": None, "ongoing": True, "duration_s": 42000}
    starts = [c["start"] for c in first["items"][1:] + rest["items"]]
    assert starts == sorted(starts, reverse=True) and len(set(starts)) == 60
    assert len(first["event_names"]) == 2
    await get(viewer_client, "cases", 404, line_id=line, alarm_id=999)
    await get(viewer_client, "cases", 422, line_id=2 ** 70, alarm_id=1)


# ─── The phone's check ────────────────────────────────────────────────────────


class TestState:
    @pytest_asyncio.fixture
    async def phone(self, viewer_client, world):
        """Follows line 1. An alarm is going on, another is over."""
        line, e = world.line1, world.event
        await follow(viewer_client, line_ids=[line])
        await imported(*world.hours(line, last=world.as_of - H), e(line, 151, 3 * H),
                       e(line, 384, 3 * H), e(line, 256, 2 * H), ago=H)

        class Phone:
            next = None

            async def check(self):
                params = {"since": self.next} if self.next else {}
                got = await get(viewer_client, "state", **params)
                self.next = got["next"]
                return got

            def age(self, by):
                """As if the last check had been `by` earlier. What one check
                reported is stamped apart from the next, which steps back a
                second and would report it again."""
                last = notify_service.Marker.decode(self.next)
                self.next = replace(
                    last, moment=last.moment - by, until=last.until - by).encode()
        return Phone()

    def seen(self, got):
        return {(c["code"], c["is_new"], c["ongoing"]) for c in got["cases"]}

    async def test_first_check_tells_the_present_only(self, phone, world):
        got = await phone.check()
        assert (got["changed"], got["first"], got["lines_total"]) == (True, True, 1)
        assert self.seen(got) == {(151, False, True)}
        assert got["alarms"][0]["name_uk"] == "Тиск"
        assert got["lines"][0]["line_name"] == "l1"

    async def test_nothing_changed_is_small_and_cheap(self, phone, world, monkeypatch):
        await phone.check()
        await imported(*world.hours(world.line1), world.event(world.line1, 999, 5 * M))
        await imported(world.event(world.line2, 151, 5 * M))

        def no(*_):
            raise AssertionError("the whole state was computed")
        monkeypatch.setattr(notify_service, "pair", no)
        assert set(await phone.check()) == {"changed", "next"}

    async def test_two_updates_between_checks(self, phone, world):
        await phone.check()
        e, line = world.event, world.line1
        phone.age(30 * M)
        await imported(e(line, 153, 50 * M), e(line, 25, 45 * M), ago=20 * M)
        await imported(*world.hours(line), e(line, 204, 10 * M), ago=10 * M)
        got = await phone.check()
        assert self.seen(got) == {(151, False, True), (153, True, False), (204, True, False)}
        assert len({c["key"] for c in got["cases"]}) == 3
        assert (await phone.check())["changed"] is False

    async def test_an_end_that_comes_later_is_not_new(self, phone, world):
        [before] = (await phone.check())["cases"]
        await imported(*world.hours(world.line1), world.event(world.line1, 23, 30 * M))
        [after] = (await phone.check())["cases"]
        assert after["key"] == before["key"]
        assert (after["is_new"], after["ongoing"], after["end"], after["duration_s"]) == (
            False, False, iso(world.as_of - 30 * M), 9000)
        assert after["in_last_update"] is True

    async def test_backfill_announces_nothing(self, phone, world):
        await phone.check()
        await imported(*[world.event(world.line1, 153, timedelta(days=d)) for d in (4, 30, 400)],
                       world.event(world.line1, 25, timedelta(days=3, hours=5)))
        assert (await phone.check())["changed"] is False

    async def test_an_alarm_that_slid_out_of_the_window(self, phone, world):
        """Announced as going on at 71 hours, ended at 73."""
        line = world.line1
        await imported(world.event(line, 153, 73 * H), ago=2 * H)
        got = await phone.check()
        assert (153, False, True) in self.seen(got)
        # Without its end it is no longer looked for.
        await imported(*world.hours(line, last=world.as_of + H))
        got = await phone.check()
        assert (got["changed"], self.seen(got)) == (True, {(151, False, True)})

    async def test_its_end_is_told(self, phone, world):
        line = world.line1
        await imported(world.event(line, 153, 73 * H), ago=2 * H)
        await phone.check()
        await imported(*world.hours(line, last=world.as_of + H), world.event(line, 25, -30 * M))
        got = await phone.check()
        ended = next(c for c in got["cases"] if c["code"] == 153)
        assert (ended["is_new"], ended["ongoing"], ended["start"]) == (
            False, False, iso(world.as_of - 73 * H))

    async def test_a_clock_that_runs_ahead(self, phone, world, monkeypatch):
        """Imported now, stamped in three hours: told once, when that comes."""
        await phone.check()
        phone.age(30 * M)
        line, ahead = world.line1, plant_now() + 3 * H
        await imported(SysArchive(line_id=line, sys_type_id=153, volume=0, period=ahead),
                       ago=20 * M)
        assert (await phone.check())["changed"] is False
        clock = plant_now
        for hours, told in ((1, False), (2.5, True), (2.6, False), (4, False)):
            monkeypatch.setattr(
                notify_service, "plant_now", lambda h=hours: clock() + h * H)
            got = await phone.check()
            assert got["changed"] is told
            if told:
                assert (153, True, True) in self.seen(got)

    async def test_the_bound_does_not_step_back_with_the_clock(self, phone, monkeypatch):
        """In autumn the wall clock goes back an hour."""
        await phone.check()
        before = notify_service.Marker.decode(phone.next).until
        clock = plant_now
        monkeypatch.setattr(notify_service, "plant_now", lambda: clock() - 59 * M)
        await phone.check()
        assert notify_service.Marker.decode(phone.next).until == before
        # Not one from next year, though.
        phone.next = replace(notify_service.Marker.decode(phone.next),
                             until=before + timedelta(days=300)).encode()
        await phone.check()
        assert notify_service.Marker.decode(phone.next).until < before

    async def test_the_window_does_not_grow(self, phone, world, monkeypatch):
        """Nothing happened, or the marker is forged: the same three days."""
        await phone.check()
        await imported(*world.hours(world.line1, last=world.as_of), ago=30 * M)
        asked = []
        real = NotifyDao.get_events

        async def spy(self, lines, alarms, since, *args, **kw):
            asked.append(since)
            return await real(self, lines, alarms, since, *args, **kw)
        monkeypatch.setattr(NotifyDao, "get_events", spy)
        phone.next = replace(notify_service.Marker.decode(phone.next),
                             as_of=datetime(2001, 1, 1)).encode()
        assert (await phone.check())["changed"] is False
        assert notify_service.Marker.decode(phone.next).as_of == world.as_of
        await imported(world.event(world.line1, 153, 10 * M))
        assert (await phone.check())["changed"] is True
        assert asked == [world.as_of - timedelta(days=3)] * 2 + [
            world.as_of - timedelta(days=3)]

    async def test_a_repeated_start_is_the_same_alarm(self, phone, world, viewer_client):
        [case] = (await phone.check())["cases"]
        await imported(*world.hours(world.line1), world.event(world.line1, 151, 30 * M))
        assert (await phone.check())["changed"] is False
        [again] = (await get(viewer_client, "state"))["cases"]
        assert (again["key"], again["start"]) == (case["key"], case["start"])
        # The report still counts two.
        row = rows(await get(viewer_client, "summary"))[world.pressure, world.line1]
        assert row["count"] == 2
        await imported(world.event(world.line1, 23, 10 * M))
        [ended] = (await phone.check())["cases"]
        assert (ended["key"], ended["is_new"], ended["ongoing"]) == (case["key"], False, False)

    async def test_the_key_moves_with_the_window(self, phone, world, viewer_client):
        """The first start leaves the window, a repeat of it stays."""
        line, e = world.line1, world.event
        await imported(e(line, 153, 72 * H), e(line, 153, 40 * H), ago=2 * H)

        def of(got):
            return [(c["start"], c["is_new"], c["ongoing"], c["end"])
                    for c in got["cases"] if c["code"] == 153]
        first, repeat = iso(world.as_of - 72 * H), iso(world.as_of - 40 * H)
        assert of(await phone.check()) == [(first, False, True, None)]
        await imported(*world.hours(line, last=world.as_of + H))
        assert of(await phone.check()) == [(repeat, False, True, None)]
        assert (await phone.check())["changed"] is False
        # What a phone without a marker sees is the same.
        assert of(await get(viewer_client, "state")) == [(repeat, False, True, None)]
        await imported(e(line, 25, H))
        assert of(await phone.check()) == [(repeat, False, False, iso(world.as_of - H))]

    async def test_an_ended_one_read_twice_keeps_its_key(self, phone, world):
        """An open import makes a check read again what the one before had told."""
        line, e = world.line1, world.event
        await imported(e(line, 153, 72 * H), e(line, 153, 40 * H), ago=2 * H)
        [key] = [c["key"] for c in (await phone.check())["cases"] if c["code"] == 153]
        phone.age(3 * H)
        await imported(*world.hours(line, last=world.as_of + H), e(line, 25, H))
        [case] = [c for c in (await phone.check())["cases"] if c["code"] == 153]
        assert (case["key"], case["ongoing"]) == (key, False)

    async def test_a_repeat_that_comes_as_the_start_leaves(self, phone, world):
        """The phone knew the alarm as ongoing: the key moves, nothing is new."""
        line, e = world.line1, world.event
        await imported(e(line, 153, 72 * H), ago=2 * H)
        await phone.check()
        await imported(*world.hours(line, last=world.as_of + H), e(line, 153, 5 * H))
        assert (153, False, True) in self.seen(await phone.check())

    async def test_a_new_alarm_after_a_week_without_contact(self, phone, world):
        """The one going on then has ended since; its end is out of reach."""
        line, e = world.line1, world.event
        await phone.check()
        last = notify_service.Marker.decode(phone.next)
        phone.next = replace(last, as_of=last.as_of - timedelta(days=8),
                             moment=last.moment - timedelta(days=8)).encode()
        await imported(e(line, 153, 200 * H), ago=timedelta(days=9))
        await imported(e(line, 25, 190 * H), e(line, 153, 2 * H))
        assert (153, True, True) in self.seen(await phone.check())

    async def test_a_late_end_cuts_an_alarm_in_two(self, phone, world):
        """And one that comes after the cut changes nothing more."""
        line, e = world.line1, world.event
        await imported(e(line, 153, 9 * H), e(line, 153, 5 * H), ago=2 * H)
        await phone.check()
        phone.age(30 * M)
        await imported(e(line, 25, 7 * H), ago=20 * M)
        got = await phone.check()
        assert {(c["start"], c["is_new"], c["ongoing"])
                for c in got["cases"] if c["code"] == 153} == {
            (iso(world.as_of - 9 * H), False, False), (iso(world.as_of - 5 * H), True, True)}
        await imported(e(line, 25, 6 * H))
        assert (await phone.check())["changed"] is False

    async def test_a_late_start_before_a_known_one_is_not_new(self, phone, world):
        line, e = world.line1, world.event
        await phone.check()
        await imported(e(line, 151, 4 * H))
        got = await phone.check()
        assert [(c["start"], c["is_new"]) for c in got["cases"]] == [
            (iso(world.as_of - 4 * H), False)]

    async def test_new_lines_bring_no_history(self, phone, world, viewer_client):
        await phone.check()
        await imported(*world.hours(world.line2), world.event(world.line2, 151, H), ago=H)
        await follow(viewer_client, line_ids=[world.line1, world.line2])
        got = await phone.check()
        assert got["changed"] and {(c["line_id"], c["is_new"]) for c in got["cases"]} == {
            (world.line1, False), (world.line2, False)}

    @pytest.mark.parametrize("bad", [
        "x", "%00", "bnVsbA", "WzEsMl0", "W1tbW1tb", "a" * 5000, "🙂",
        # [1,"2026-12-20T00:00:00+02:00","x",null,null] and a year 1
        "WzEsIjIwMjYtMTItMjBUMDA6MDA6MDArMDI6MDAiLCJ4IixudWxsLG51bGxd",
        "WzEsIjAwMDEtMDEtMDFUMDA6MDA6MDAiLCJ4IixudWxsLG51bGxd",
        # Formats of before, whole and right.
        forged(1, OLD, "x", None, None),
        forged(2, OLD, "x", OLD, OLD, OLD, [[1, 151, OLD]]),
        forged(3, OLD, "x", None, None),
        forged(3, OLD, "x", None, None, None),
        forged(3, OLD, "x", None, None, 5),
        forged(3, OLD, "x", None, [1], OLD),
    ])
    async def test_a_bad_marker_starts_over(self, phone, viewer_client, bad):
        got = await get(viewer_client, "state", since=bad)
        assert got["first"] is True and self.seen(got) == {(151, False, True)}

    async def test_nothing_followed(self, viewer_client, world):
        got = await get(viewer_client, "state")
        assert (got["cases"], got["lines_total"], got["as_of"]) == ([], 0, None)
        assert (await get(viewer_client, "state", since=got["next"]))["changed"] is False


async def test_new_line_of_a_followed_lumg(viewer_client, world):
    await follow(viewer_client, lumg_ids=[world.lumg1])
    [line] = await save(Line(line=7, name="new", meter=False, gas_volume_calc_id=world.calc1))
    await save(Lumg(name="other", branch_id=world.branch1))
    await imported(*world.hours(line), world.event(line, 151, H))
    got = await get(viewer_client, "summary")
    assert (got["lines_total"], set(rows(got))) == (2, {(world.pressure, line)})
