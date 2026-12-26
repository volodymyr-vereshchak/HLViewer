"""Alarm notifications where it is easy to be wrong: rights that change, equal
timestamps, parallel saves, lines that lag, the nights the clocks change."""
import asyncio
import base64
import json
import random
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, text

from backend.db.engine import async_session_factory
from backend.db.models import HourlyArchive, Line, NotifyAlarm, SysArchive
from backend.services import notify_service
from backend.services.alarm_cases import plant_now
from backend.services.notify_service import Marker
from tests.conftest import VIEWER_PASSWORD, VIEWER_USERNAME
from tests.integration.test_notify_ep import (  # noqa: F401 (fixture)
    H, M, alarm, follow, get, imported, iso, put, rows, save, world,
)
from tests.integration.test_notify_phone_simulation import Memory

NOTHING = {"branch_ids": [], "lumg_ids": [], "line_ids": []}


async def login(client):
    resp = await client.post("/auth/login", json={
        "username": VIEWER_USERNAME, "password": VIEWER_PASSWORD})
    assert resp.status_code == 200


# ─── Rights ───────────────────────────────────────────────────────────────────


async def test_rights_taken_away_and_given_back(  # noqa: F811
    scoped_viewer_client, admin_client, seed_users, world
):
    phone, w = scoped_viewer_client, world
    await imported(*w.hours(w.line1), *w.hours(w.line2),
                   w.event(w.line1, 151, H), w.event(w.line2, 151, H), ago=H)
    await follow(phone, branch_ids=[w.branch1])
    marker = (await get(phone, "state"))["next"]

    async def rights(*branches):
        resp = await admin_client.patch(
            f"/auth/users/{seed_users['viewer']}", json={"branch_ids": list(branches)})
        assert resp.status_code == 200, resp.text
        # The old session is dead at once, for every address.
        for path in ("state", "settings", "summary"):
            await get(phone, path, 401)
        await login(phone)

    await rights(w.branch2)
    got = await get(phone, "state", since=marker)
    # The alarm of the lost branch goes off the screen; no trace of its line.
    assert (got["changed"], got["cases"], got["lines"], got["lines_total"]) == (True, [], [], 0)
    assert (await get(phone, "settings"))["scope"] == NOTHING
    assert set(rows(await get(phone, "summary", scope="all"))) == {(w.constant, w.line2)}
    await get(phone, "cases", 404, line_id=w.line1, alarm_id=w.pressure, scope="all")
    await put(phone, 422, scope={"branch_ids": [w.branch1]})

    await rights(w.branch1, w.branch2)
    assert (await get(phone, "settings"))["scope"]["branch_ids"] == [w.branch1]
    [case] = (await get(phone, "state", since=got["next"]))["cases"]
    assert (case["line_id"], case["is_new"]) == (w.line1, False)


async def test_a_marker_of_somebody_else_shows_nothing_of_theirs(  # noqa: F811
    scoped_viewer_client, admin_client, world
):
    w = world
    await follow(admin_client, branch_ids=[w.branch1, w.branch2])
    marker = (await get(admin_client, "state"))["next"]
    await imported(*w.hours(w.line1), *w.hours(w.line2),
                   w.event(w.line1, 151, H), w.event(w.line2, 151, H))
    await follow(scoped_viewer_client, branch_ids=[w.branch1])
    got = await get(scoped_viewer_client, "state", since=marker)
    assert {c["line_id"] for c in got["cases"]} == {w.line1}
    assert "Філія 2" not in json.dumps(got, ensure_ascii=False)


async def test_a_viewer_writes_his_settings_and_nothing_near_them(  # noqa: F811
    viewer_client, world
):
    body = {"alarm_ids": [], "active": False, "name_uk": "x", "name_ru": "x"}
    for path in ("/notify/settings/", "/notify/settings/1", "/notify/settingsx",
                 "/notify/settings%2F", "//notify/settings", "/notify/settings;x",
                 "/notify/settings/%2e%2e/alarms/1", "/notify/settings%2F..%2Falarms%2F1",
                 "/notify/alarms/1%0A", "/notify/alarms%0A", "/notify/alarms/",
                 "/x/notify/settings", "/notify/SETTINGS", "/notify/summary", "/notify/state"):
        for method in ("PUT", "POST", "PATCH", "DELETE"):
            resp = await viewer_client.request(method, path, json=body)
            assert resp.status_code in (403, 404, 405), (method, path, resp.status_code)
    for method in ("POST", "PATCH", "DELETE"):
        resp = await viewer_client.request(method, "/notify/settings", json=body)
        assert resp.status_code == 405
    assert not (await get(viewer_client, "settings"))["alarms_configured"]
    async with async_session_factory() as session:
        assert (await session.get(NotifyAlarm, 1)).active


async def test_an_alarm_of_the_preset_is_never_deleted(admin_client, world):  # noqa: F811
    resp = await admin_client.delete(f"/notify/alarms/{world.pressure}")
    assert resp.status_code == 405
    await get(admin_client, f"alarms/{world.pressure}")


# ─── Parallel saves ───────────────────────────────────────────────────────────


def plain(choice):
    return [sorted(choice["alarm_ids"]), *(sorted(choice["scope"][k]) for k in sorted(NOTHING))]


@pytest.mark.parametrize("saved_before", [False, True])
async def test_parallel_saves_of_one_choice(viewer_client, world, saved_before):  # noqa: F811
    """The last one stands whole: never a mixture, never an error."""
    w = world
    if saved_before:
        await put(viewer_client, alarm_ids=[w.single], scope={"line_ids": [w.line2]})
    one = {"alarm_ids": [w.pressure, w.sensor], "scope": {
        "branch_ids": [w.branch1], "lumg_ids": [w.lumg1], "line_ids": [w.line1]}}
    two = {"alarm_ids": [w.sensor, w.constant], "scope": {
        "branch_ids": [w.branch2], "lumg_ids": [w.lumg2, w.lumg1], "line_ids": []}}
    none = {"alarm_ids": [], "scope": NOTHING}
    for _ in range(8):
        sent = [one, two, none, one, two]
        await asyncio.gather(*(put(viewer_client, **body) for body in sent))
        got = await get(viewer_client, "settings")
        assert plain(got) in [plain(body) for body in sent]


async def test_parallel_saves_of_the_two_halves(viewer_client, world):  # noqa: F811
    await asyncio.gather(put(viewer_client, alarm_ids=[world.sensor]),
                         put(viewer_client, scope={"line_ids": [world.line1]}))
    got = await get(viewer_client, "settings")
    assert (got["alarm_ids"], got["scope"]["line_ids"]) == ([world.sensor], [world.line1])
    assert got["alarms_configured"] and got["scope_configured"]


# ─── Paging ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("has_end", [False, True])
async def test_pages_with_equal_times(viewer_client, world, has_end):  # noqa: F811
    """45 codes of one alarm, all at three moments."""
    w, codes = world, range(1000, 1045)
    kind = await alarm("Багато", *((33, c, has_end) for c in codes))
    events = [w.event(w.line1, c, (c % 3 + 1) * H) for c in codes]
    if has_end:
        events += [w.event(w.line1, c - 128, (c % 3 + 1) * H - 5 * M) for c in codes]
    random.Random(1).shuffle(events)
    await imported(*w.hours(w.line1, 5), *events)
    ask = dict(line_id=w.line1, alarm_id=kind, scope="all")
    whole = await get(viewer_client, "cases", **ask, limit=500)
    assert whole["total"] == len(whole["items"]) == 45
    pages = []
    for skip in range(0, 49, 7):
        pages += (await get(viewer_client, "cases", **ask, skip=skip, limit=7))["items"]
    assert pages == whole["items"]
    assert len({c["key"] for c in pages}) == 45
    assert (await get(viewer_client, "cases", **ask, skip=45))["items"] == []


# ─── Summary and cases agree ──────────────────────────────────────────────────


async def agree(client, scope="all"):
    """Every row of the summary against its own cases."""
    wrong = []
    for period in ("last", "24h", "3d"):
        table = await get(client, "summary", period=period, scope=scope)
        for (kind, line), row in rows(table).items():
            own = await get(client, "cases", line_id=line, alarm_id=kind, period=period,
                            scope=scope, limit=500)
            for name in ("count", "total_s", "ongoing", "data_until"):
                if own[name] != row[name]:
                    wrong.append((period, kind, line, name, row[name], own[name]))
            for name in ("as_of", "window_from", "period_from", "period_to", "update"):
                if own[name] != table[name]:
                    wrong.append((period, kind, line, name, table[name], own[name]))
            assert own["total"] == len(own["items"])
    return wrong


@pytest.mark.parametrize("seed", range(5))
async def test_many_lines_with_different_lags(viewer_client, world, seed):  # noqa: F811
    w, rng = world, random.Random(seed)
    lines = [w.line1, w.line2, *await save(*(
        Line(line=n, name=f"x{n}", meter=False, gas_volume_calc_id=w.calc1)
        for n in range(2, 8)))]
    for line in lines:
        lag = rng.choice((0, 2, 5, 30, 80)) * H
        codes = (151,) if line == w.line2 else (151, 153, 384, 128, 204)
        events = {(code - rng.choice((0, 128)) if code != 204 else code,
                   lag + timedelta(minutes=rng.randint(0, 90 * 60)))
                  for code in codes for _ in range(rng.randint(0, 9))}
        await imported(*w.hours(line, rng.randint(1, 6), last=w.as_of - lag),
                       *(w.event(line, code, before) for code, before in events),
                       ago=lag + timedelta(minutes=rng.randint(0, 50)))
    await follow(viewer_client, line_ids=lines[:4])
    for scope in ("all", "mine"):
        assert await agree(viewer_client, scope) == []


async def test_a_line_exactly_an_hour_behind(viewer_client, world):  # noqa: F811
    """Line 1 is an hour behind; its newest event, of another alarm, lies in
    that hour. The line's data reach to it for every alarm of the line."""
    w = world
    await imported(*w.hours(w.line2), *w.hours(w.line1, last=w.as_of - H),
                   w.event(w.line1, 151, 3 * H), w.event(w.line1, 384, 30 * M))
    row = rows(await get(viewer_client, "summary", scope="all"))[w.pressure, w.line1]
    assert (row["data_until"], row["total_s"]) == (iso(w.as_of - 30 * M), 9000)
    assert await agree(viewer_client) == []


async def test_an_event_of_a_clock_slightly_ahead(  # noqa: F811
    viewer_client, world, monkeypatch
):
    """The event of another alarm lies between now and an hour from now."""
    w = world
    monkeypatch.setattr(notify_service, "plant_now", lambda: w.as_of + 10 * M)
    await imported(*w.hours(w.line1), w.event(w.line1, 151, 3 * H),
                   w.event(w.line1, 384, -40 * M))
    assert await agree(viewer_client) == []


async def test_the_update_does_not_begin_after_it_ends(  # noqa: F811
    viewer_client, world
):
    """Hours came, and later an event exactly an hour past the last of them."""
    w = world
    await imported(*w.hours(w.line1), ago=30 * M)
    await imported(w.event(w.line1, 151, -H))
    update = (await get(viewer_client, "summary", scope="all"))["update"]
    assert update["hours_from"] <= update["hours_to"]


# ─── Midnight and the clocks ──────────────────────────────────────────────────


class TestClocks:
    def at(self, monkeypatch, now):
        monkeypatch.setattr(notify_service, "plant_now", lambda: now)

    def hour(self, line, period):
        return HourlyArchive(
            period=period, volume=1.0, w_volume_dp=0.0, pressure=5.0, temperature=20.0,
            density=0.7, line_id=line)

    async def store(self, created, *items):
        """`created`: on the database's clock, which is UTC."""
        for item in items:
            item.created_at = created
        await save(*items)

    def event(self, line, code, period):
        return SysArchive(line_id=line, sys_type_id=code, volume=0, period=period)

    async def test_database_is_on_utc(self, world):  # noqa: F811
        async with async_session_factory() as session:
            assert (await session.execute(text("SHOW timezone"))).scalar_one() in (
                "UTC", "Etc/UTC")

    async def test_after_midnight(self, viewer_client, world, monkeypatch):  # noqa: F811
        """00:20 in Kyiv is 22:20 of the day before in the database."""
        w = world
        self.at(monkeypatch, datetime(2026, 12, 22, 0, 20))
        await self.store(datetime(2026, 12, 21, 22, 15),
                         self.hour(w.line1, datetime(2026, 12, 21, 23)),
                         self.event(w.line1, 151, datetime(2026, 12, 21, 23, 50)),
                         self.event(w.line1, 384, datetime(2026, 12, 22, 0, 5)))
        got = await get(viewer_client, "summary", scope="all")
        assert (got["as_of"], got["update"]["at"]) == (
            "2026-12-22T00:00:00", "2026-12-22T00:15:00")
        assert {k: r["total_s"] for k, r in rows(got).items()} == {
            (w.pressure, w.line1): 900, (w.sensor, w.line1): 0}
        assert await agree(viewer_client) == []

    @pytest.mark.parametrize("now,created,last_hour,start,at,seconds", [
        # 04:00 becomes 03:00: an import in each of the two hours 03:00-04:00.
        (datetime(2026, 10, 25, 3, 20), datetime(2026, 10, 25, 0, 15), datetime(2026, 10, 25, 2),
         datetime(2026, 10, 25, 1), "2026-10-25T03:15:00", 2 * 3600),
        (datetime(2026, 10, 25, 3, 20), datetime(2026, 10, 25, 1, 15), datetime(2026, 10, 25, 2),
         datetime(2026, 10, 25, 1), "2026-10-25T03:15:00", 2 * 3600),
        # The morning after: 02:00-08:00 took seven hours.
        (datetime(2026, 10, 25, 8, 20), datetime(2026, 10, 25, 6, 15), datetime(2026, 10, 25, 7),
         datetime(2026, 10, 25, 2), "2026-10-25T08:15:00", 7 * 3600),
        # 03:00 becomes 04:00: 02:00-08:00 took five.
        (datetime(2027, 3, 28, 8, 20), datetime(2027, 3, 28, 5, 15), datetime(2027, 3, 28, 7),
         datetime(2027, 3, 28, 2), "2027-03-28T08:15:00", 5 * 3600),
        (datetime(2027, 3, 28, 4, 20), datetime(2027, 3, 28, 1, 15), datetime(2027, 3, 28, 2),
         datetime(2027, 3, 28, 2), "2027-03-28T04:15:00", 3600),
    ])
    async def test_change_of_time(  # noqa: F811
        self, viewer_client, world, monkeypatch, now, created, last_hour, start, at, seconds
    ):
        line = world.line1
        self.at(monkeypatch, now)
        await self.store(created, self.hour(line, last_hour), self.event(line, 151, start))
        got = await get(viewer_client, "summary", scope="all")
        assert got["update"]["at"] == at
        [row] = rows(got).values()
        assert (row["ongoing"], row["total_s"]) == (True, seconds)
        assert await agree(viewer_client) == []

    async def test_a_phone_through_the_autumn_night(  # noqa: F811
        self, viewer_client, world, monkeypatch
    ):
        """An alarm of 03:50 ends at 03:10, after the clock went back."""
        line, day = world.line1, datetime(2026, 10, 25)
        await follow(viewer_client, line_ids=[line])
        self.at(monkeypatch, day.replace(hour=3, minute=5))
        await imported(self.hour(line, day.replace(hour=2)), ago=2 * H)
        marker = (await get(viewer_client, "state"))["next"]

        async def step(hour, minute, *items):
            nonlocal marker
            self.at(monkeypatch, day.replace(hour=hour, minute=minute))
            await imported(*items)
            # Or the next check would tell of it again.
            await asyncio.sleep(1.1)
            got = await get(viewer_client, "state", since=marker)
            marker = got["next"]
            return got

        [began] = (await step(3, 55, self.event(line, 151, day.replace(hour=3, minute=50))))[
            "cases"]
        assert began["is_new"] and began["ongoing"]
        # The clock went back: 03:20 for the second time.
        [over] = (await step(3, 20, self.event(line, 23, day.replace(hour=3, minute=10))))["cases"]
        assert (over["key"], over["ongoing"], over["is_new"], over["duration_s"]) == (
            began["key"], False, False, 1200)
        # A new one in the second pass, and it stays.
        [again] = (await step(3, 45, self.event(line, 384, day.replace(hour=3, minute=40))))[
            "cases"]
        assert (again["code"], again["is_new"], again["ongoing"]) == (384, True, True)
        assert (await step(4, 30, self.hour(line, day.replace(hour=3))))["changed"] is False


# ─── The phone's check ────────────────────────────────────────────────────────


async def test_two_imports_open_at_once(viewer_client, world):  # noqa: F811
    """The later one commits first; neither alarm is lost."""
    from backend.db.dao.sys_archive_dao import SysArchiveDao
    from backend.db.engine import update_session_factory
    from backend.db.models import SYS_ARCHIVE_CONSTRAINT
    w = world
    await follow(viewer_client, branch_ids=[w.branch1])
    await imported(*w.hours(w.line1), ago=H)
    marker = (await get(viewer_client, "state"))["next"]

    async def check():
        nonlocal marker
        got = await get(viewer_client, "state", since=marker)
        marker = got["next"]
        return {c["code"] for c in got.get("cases", ()) if c["is_new"]}

    async def commit(session, code):
        await SysArchiveDao(session).bulk_upsert_via_copy([dict(
            line_id=w.line1, sys_type_id=code, period=w.as_of - 20 * M, volume=0.0)],
            SYS_ARCHIVE_CONSTRAINT, overwrite_on="volume")

    async with update_session_factory() as early, update_session_factory() as late:
        await early.execute(text("SELECT 1"))
        await asyncio.sleep(1.2)
        await late.execute(text("SELECT 1"))
        await asyncio.sleep(1.2)
        assert await check() == set()
        await commit(late, 151)
        assert 151 in await check()
        await asyncio.sleep(1.2)
        await check()
        await commit(early, 384)
    assert 384 in await check()
    await asyncio.sleep(1.2)
    await check()
    assert await check() == set()


async def test_the_edge_of_the_marker(viewer_client, world):  # noqa: F811
    """Strictly later than the marker's moment is news, to the microsecond."""
    w = world
    await follow(viewer_client, line_ids=[w.line1])
    await imported(*w.hours(w.line1), ago=2 * H)
    first = (await get(viewer_client, "state"))["next"]
    moment = Marker.decode(first).moment
    for code, created in ((151, moment), (153, moment + timedelta(microseconds=1))):
        event = w.event(w.line1, code, H)
        event.created_at = created
        await save(event)
    got = await get(viewer_client, "state", since=first)
    assert {c["code"]: c["is_new"] for c in got["cases"]} == {151: False, 153: True}


async def test_a_late_end_inside_a_repeated_alarm(viewer_client, world):  # noqa: F811
    """Starts at -5h and -2h are one alarm. Then the end of -3h arrives late:
    they were two, and the second one has never been announced."""
    w, line = world, world.line1
    await follow(viewer_client, line_ids=[line])
    await imported(*w.hours(line), ago=3 * H)
    marker = (await get(viewer_client, "state"))["next"]
    await imported(w.event(line, 151, 5 * H), w.event(line, 151, 2 * H))
    got = await get(viewer_client, "state", since=marker)
    assert [(c["start"], c["is_new"]) for c in got["cases"]] == [(iso(w.as_of - 5 * H), True)]
    await asyncio.sleep(1.1)
    marker = (await get(viewer_client, "state", since=got["next"]))["next"]
    await imported(w.event(line, 23, 3 * H))
    got = await get(viewer_client, "state", since=marker)
    assert {(c["start"], c["ongoing"], c["is_new"]) for c in got["cases"]} == {
        (iso(w.as_of - 5 * H), False, False), (iso(w.as_of - 2 * H), True, True)}


async def test_a_followed_line_is_deleted(viewer_client, world):  # noqa: F811
    w = world
    await follow(viewer_client, line_ids=[w.line1, w.line2])
    await imported(*w.hours(w.line1), *w.hours(w.line2),
                   w.event(w.line1, 151, H), w.event(w.line2, 151, H), ago=H)
    got = await get(viewer_client, "state")
    assert len(got["cases"]) == 2
    async with async_session_factory() as session:
        await session.execute(delete(Line).where(Line.id == w.line1))
        await session.commit()
    got = await get(viewer_client, "state", since=got["next"])
    assert [(c["line_id"], c["is_new"]) for c in got["cases"]] == [(w.line2, False)]
    assert (await get(viewer_client, "settings"))["scope"]["line_ids"] == [w.line2]


async def test_forged_markers(viewer_client, world):  # noqa: F811
    """Whatever comes: no 500, and nothing older than the three days."""
    w = world
    await follow(viewer_client, line_ids=[w.line1])
    await imported(*w.hours(w.line1), w.event(w.line1, 151, H), w.event(w.line1, 153, 80 * H),
                   w.event(w.line1, 204, 100 * H), ago=H)
    good = (await get(viewer_client, "state"))["next"]
    body = json.loads(base64.urlsafe_b64decode(good + "=" * (-len(good) % 4)))
    old, far = "2000-01-01T00:00:00", "2099-12-31T23:59:59"
    values = [None, True, 0, -1, 2 ** 70, 1e400, float("nan"), "", "x", old, far, [], {}, [[]],
              [[w.line1, 151, old]], [[w.line1, 151, far]], [[1e400, 151, old]],
              [["1" * 5000, 1, old]], [[w.line1, 151]], "2026-10-25T03:30:00", "0001-01-01",
              "2026-12-20T00:00:00Z", "9999-12-31T23:59:59.999999", "\x00", "\ud800"]
    forged = [json.dumps(b) for i in range(len(body)) for v in values
              for b in [[*body[:i], v, *body[i + 1:]]]]
    forged += [json.dumps(body[:-1]), json.dumps([1, *body[1:5]]), json.dumps([*body, 1]),
               json.dumps([2, old, body[2], old, old, old, []]),
               json.dumps([2, far, body[2], far, far, far, []]), "[" * 4000, "\xff"]
    for raw in forged:
        since = base64.urlsafe_b64encode(raw.encode("utf8", "replace")).decode()
        got = await get(viewer_client, "state", since=since)
        assert "next" in got and Marker.decode(got["next"]), raw
        for case in got.get("cases", ()):
            assert case["code"] == 151, raw
    for since in ("=", "====", "%", " ", "\n", good + "=", good[:-3], good[5:], good * 40):
        await get(viewer_client, "state", since=since)


async def test_an_alarm_that_ended_during_an_import_is_told_once(  # noqa: F811
    viewer_client, world
):
    """A start announced at 71 hours, its repeat and its end arrive together
    while another import is still open, so the next check reads them again. By
    then the first start is out of the window and the key may move, but a phone
    that follows StateOut sounds once and knows the end."""
    from backend.db.engine import update_session_factory
    w, line = world, world.line1
    await follow(viewer_client, line_ids=[line])
    await imported(*w.hours(line, last=w.as_of - H), ago=3 * H)
    old = Marker.decode((await get(viewer_client, "state"))["next"])
    await imported(w.event(line, 151, 72 * H - 30 * M), ago=2 * H)
    # As if that marker were three hours old.
    marker = replace(old, moment=old.moment - 3 * H).encode()
    phone, sounds = Memory(), []

    async def check():
        nonlocal marker
        got = await get(viewer_client, "state", since=marker)
        marker = got["next"]
        sounds.extend(phone.take(got))

    await check()
    assert len(sounds) == 1
    async with update_session_factory() as other:
        await other.execute(text("SELECT 1"))
        await imported(*w.hours(line, last=w.as_of + H), w.event(line, 151, 5 * H),
                       w.event(line, 23, 4 * H))
        await check()
        await asyncio.sleep(1.2)
        await check()
    await check()
    assert len(sounds) == 1, sounds
    assert {c["end"] for c in phone.known.values()} == {iso(w.as_of - 4 * H)}


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("ended", [6 * H, 60 * H, 100 * H, 160 * H])
@pytest.mark.parametrize("away", [147 * H, 170 * H, 240 * H])
async def test_a_phone_off_for_more_than_six_days(  # noqa: F811
    viewer_client, world, monkeypatch, away, ended, repeated
):
    """The alarm it knew ended `ended` after it went off; another of the same
    code began five hours before it is on again, and goes on."""
    if ended > away - 10 * H:
        pytest.skip("the end would come after the new start")
    w, line = world, world.line1
    went_off = w.as_of - away
    await follow(viewer_client, line_ids=[line])
    phone, back_on = Memory(), w.as_of + 10 * M
    monkeypatch.setattr(notify_service, "plant_now", lambda: went_off + 10 * M)
    await imported(*w.hours(line, last=went_off), w.event(line, 151, away + 2 * H), ago=away)
    got = await get(viewer_client, "state")
    assert phone.take(got) == [] and len(phone.ongoing) == 1
    old = Marker.decode(got["next"])
    marker = replace(old, moment=old.moment - away + H).encode()

    monkeypatch.setattr(notify_service, "plant_now", lambda: back_on)
    repeats = [w.event(line, 151, away - ended + H)] if repeated else []
    await imported(*w.hours(line, int(away / H)), *repeats,
                   w.event(line, 23, away - ended), w.event(line, 151, 5 * H), ago=H)
    got = await get(viewer_client, "state", since=marker)
    assert [c["start"] for c in phone.take(got) if c["ongoing"]] == [iso(w.as_of - 5 * H)]
    assert [c["start"] for c in phone.ongoing] == [iso(w.as_of - 5 * H)]
    assert phone.take(await get(viewer_client, "state", since=got["next"])) == []


class TestOneAlarmOrTwo:
    """A phone that has heard of nothing yet, on 21.12.2026."""

    @pytest_asyncio.fixture
    async def step(self, viewer_client, world, monkeypatch):  # noqa: F811
        monkeypatch.setattr(notify_service, "plant_now", lambda: datetime(2026, 12, 21, 7, 20))
        phone, line, marker = Memory(), world.line1, None
        await follow(viewer_client, line_ids=[line])

        async def step(*events):
            """Import (code, hour) and check: what sounds."""
            nonlocal marker
            for code, hour in events:            # stored in this order
                await imported(SysArchive(line_id=line, sys_type_id=code, volume=0,
                                          period=datetime(2026, 12, 21, hour)))
            await asyncio.sleep(1.1)
            got = await get(viewer_client, "state", **({"since": marker} if marker else {}))
            marker = got["next"]
            return sorted(c["start"][11:16] for c in phone.take(got))

        step.phone = phone
        await imported(*world.hours(line, last=datetime(2026, 12, 21, 7)), ago=H)
        assert await step() == []
        return step

    def spans(self, step):
        return sorted((c["start"][11:16], c["end"] and c["end"][11:16])
                      for c in step.phone.known.values())

    @pytest.mark.parametrize("together", [False, True])
    async def test_the_next_begins_the_second_the_last_one_ends(self, step, together):
        if together:
            assert await step((151, 1), (23, 3), (151, 3)) == ["01:00", "03:00"]
        else:
            assert await step((151, 1), (23, 3)) == ["01:00"]
            assert await step((151, 3)) == ["03:00"]
        assert self.spans(step) == [("01:00", "03:00"), ("03:00", None)]
        assert await step((23, 6)) == []
        assert self.spans(step) == [("01:00", "03:00"), ("03:00", "06:00")]

    async def test_a_late_start_before_a_finished_alarm(self, step):
        assert await step((151, 5), (23, 6)) == ["05:00"]
        assert await step((151, 4)) == []
        assert self.spans(step) == [("04:00", "06:00")]

    @pytest.mark.parametrize("ended", [False, True])
    async def test_a_late_start_of_an_alarm_read_twice(self, step, ended):
        """The alarm of 05:00 sounds while another import is open, so the next
        check reads it again. Meanwhile its start of 04:00 has come. It is one
        alarm that goes on in the window: one sound."""
        from backend.db.engine import update_session_factory
        async with update_session_factory() as other:
            await other.execute(text("SELECT 1"))
            assert await step((151, 5), *([(23, 6)] if ended else [])) == ["05:00"]
            assert await step((151, 4)) == []
        assert self.spans(step) == [("04:00", "06:00" if ended else None)]

    async def test_a_late_start_whose_end_comes_later_still(self, step):
        """The accepted exception. The start of 03:00 is taken for the alarm of
        05:00; when its end of 04:00 comes there are two, and two sounds in all."""
        assert await step((151, 5)) == ["05:00"]
        assert await step((151, 3)) == []
        assert self.spans(step) == [("03:00", None)]
        assert await step((23, 4)) == ["05:00"]
        assert self.spans(step) == [("03:00", "04:00"), ("05:00", None)]

    async def test_seen_stays_with_a_late_start(self, step):
        """Known and looked at from 05:00; its start of 04:00 comes, then its end."""
        assert await step((151, 5)) == ["05:00"]
        assert [c["seen"] for c in step.phone.known.values()] == [False]
        step.phone.look()
        assert await step((151, 4)) == []
        assert await step((23, 6)) == []
        assert self.spans(step) == [("04:00", "06:00")]
        assert [c["seen"] for c in step.phone.known.values()] == [True]
        # Another alarm of the code has not been looked at.
        assert await step((151, 7)) == ["07:00"]
        assert sorted((c["start"][11:16], c["seen"]) for c in step.phone.known.values()) == [
            ("04:00", True), ("07:00", False)]

    async def test_a_first_answer_passes_no_seen_on(self, step, viewer_client):
        """The marker is lost. The alarm looked at is over and another goes on:
        no sound, but nobody has looked at it."""
        assert await step((151, 1)) == ["01:00"]
        step.phone.look()
        await imported(SysArchive(line_id=1, sys_type_id=23, volume=0,
                                  period=datetime(2026, 12, 21, 3)),
                       SysArchive(line_id=1, sys_type_id=151, volume=0,
                                  period=datetime(2026, 12, 21, 5)))
        got = await get(viewer_client, "state", since="unreadable")
        assert got["first"] and step.phone.take(got) == []
        assert [(c["start"][11:16], c["ongoing"], c["seen"])
                for c in step.phone.known.values()] == [("05:00", True, False)]


@pytest.mark.parametrize("looked", [False, True])
async def test_seen_stays_when_the_first_start_leaves_the_window(  # noqa: F811
    viewer_client, world, looked
):
    w, line, phone = world, world.line1, Memory()
    await follow(viewer_client, line_ids=[line])
    await imported(*w.hours(line), w.event(line, 151, 72 * H - 30 * M),
                   w.event(line, 151, 5 * H), ago=H)
    got = await get(viewer_client, "state")
    assert phone.take(got) == []
    [first] = phone.known
    if looked:
        phone.look()
    await imported(*w.hours(line, last=w.as_of + H))
    got = await get(viewer_client, "state", since=got["next"])
    assert got["changed"] and phone.take(got) == []
    [(key, case)] = phone.known.items()
    assert key != first and case["start"] == iso(w.as_of - 5 * H)
    assert (case["ongoing"], case["seen"]) == (True, looked)


async def test_the_very_first_import_of_a_line(viewer_client, world):  # noqa: F811
    """Only an event a little ahead of the clock: no hours, nothing before now."""
    w = world
    await follow(viewer_client, line_ids=[w.line1])
    marker = (await get(viewer_client, "state"))["next"]
    await imported(SysArchive(line_id=w.line1, sys_type_id=151, volume=0,
                              period=plant_now() + 20 * M))
    for period in ("last", "24h", "3d"):
        await get(viewer_client, "summary", period=period)
        await get(viewer_client, "cases", line_id=w.line1, alarm_id=w.pressure, period=period)
    await get(viewer_client, "state", since=marker)
    # The same with another line that has data.
    await follow(viewer_client, line_ids=[w.line1, w.line2])
    await imported(*w.hours(w.line2))
    assert await agree(viewer_client, "mine") == []
    got = await get(viewer_client, "state", since=marker)
    assert [(c["line_id"], c["ongoing"]) for c in got["cases"]] == [(w.line1, True)]


@pytest.mark.parametrize("left_the_window", [False, pytest.param(True, marks=pytest.mark.xfail(
    strict=True, reason="needs events of one code to arrive out of order, "
                        "which the devices' archives do not do"))])
async def test_a_known_alarm_cut_in_two_after_it_ended(  # noqa: F811
    viewer_client, world, left_the_window
):
    """Known from -71h to -20h. Then an end of -60h and a start of -40h arrive
    late: these were two alarms, and the second one has never sounded. It has
    to, also when the first start has left the window meanwhile."""
    w, line, phone, marker = world, world.line1, Memory(), None
    await follow(viewer_client, line_ids=[line])

    async def check():
        nonlocal marker
        got = await get(viewer_client, "state", **({"since": marker} if marker else {}))
        marker = got["next"]
        return [c["start"] for c in phone.take(got)]

    await imported(*w.hours(line, last=w.as_of - H), w.event(line, 151, 71 * H + 30 * M), ago=H)
    assert await check() == [] and len(phone.ongoing) == 1
    await imported(*w.hours(line), w.event(line, 23, 20 * H))
    assert await check() == [] and phone.ongoing == []
    if left_the_window:
        await imported(*w.hours(line, last=w.as_of + H))
        await check()
        await asyncio.sleep(1.1)
        await check()
    await imported(w.event(line, 23, 60 * H), w.event(line, 151, 40 * H))
    assert await check() == [iso(w.as_of - 40 * H)]
