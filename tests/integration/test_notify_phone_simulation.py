"""A phone over many checks: random imports, checked against a model of the plant.

The clock of the plant is a variable. Imports go the way the updater writes
them, so `created_at` is the database's own. "An hour passes" between an import
and a check by moving what is stored, and the moment in the phone's marker, an
hour back: otherwise the second that get_check_moment takes off would bring
every alarm twice. Sometimes it does.

The phone does what is agreed for it (StateOut) and nothing else.

More seeds: NOTIFY_SIM_SEEDS=200 pytest tests/integration/test_notify_phone_simulation.py
"""
import asyncio
import os
import random
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from backend.db.dao.hourly_archive_dao import HourlyArchiveDao
from backend.db.dao.sys_archive_dao import SysArchiveDao
from backend.db.engine import async_session_factory, update_session_factory
from backend.db.models import SYS_ARCHIVE_CONSTRAINT, Line
from backend.services import notify_service
from backend.services.notify_service import Marker
from tests.integration.test_notify_ep import H, get, put, save, world  # noqa: F401 (fixture)

WINDOW = timedelta(days=3)
SEEDS = range(int(os.getenv("NOTIFY_SIM_SEEDS", "8")))
STEPS = 30
# Starts, like ends, may arrive after later events of their code.
LATE_STARTS = True
LATE_SHARE = 0.1


@dataclass
class Alarm:
    """One alarm as the device lived it: starts (repeats included) and an end."""
    run: tuple                            # line, start code
    starts: list = field(default_factory=list)
    end: datetime | None = None


class Plant:
    """What the devices produced and what of it the database has."""

    def __init__(self, world, lines, rng, now):  # noqa: F811
        self.rng, self.now = rng, now
        w = world
        self.alarm_of = {}
        for line in lines:
            codes = {151: w.constant} if line == w.line2 else {
                151: w.pressure, 153: w.pressure, 384: w.sensor, 128: w.sensor, 204: w.single}
            self.alarm_of |= {(line, code): alarm for code, alarm in codes.items()}
        self.lines = lines
        # The clock of one device runs ahead.
        self.ahead = {line: timedelta(0) for line in lines}
        self.ahead[rng.choice(lines)] = 4 * H
        self.produced = {run: now - 90 * H for run in self.alarm_of}
        self.going = {run: False for run in self.alarm_of}
        self.waiting = defaultdict(list)   # run: events not imported yet, in order
        self.stored = []                   # (run, period, is_start), committed
        self.hours_to = {line: now - 90 * H for line in lines}

    def live(self, hours):
        """The devices work for some hours."""
        rng = self.rng
        self.now += hours * H
        for run in self.alarm_of:
            at = max(self.produced[run], self.now - 90 * H)
            while (at := at + timedelta(seconds=rng.randint(600, 60 * 3600))) < self.now:
                code = run[1]
                if code == 204:
                    starts = True
                else:
                    # A start of what is going on is a repeat.
                    starts = not self.going[run] or rng.random() < 0.5
                    self.going[run] = starts
                self.waiting[run].append((run, at + self.ahead[run[0]], starts))
                self.produced[run] = at

    def next_import(self):
        """Not every line, not every alarm: the rest comes late."""
        rng = self.rng
        events, hours = [], []
        for line in self.lines:
            if rng.random() < 0.25:
                continue
            until = self.now.replace(minute=0, second=0, microsecond=0) - rng.randint(0, 2) * H
            while self.hours_to[line] < until:
                hours.append((line, self.hours_to[line].replace(minute=0, second=0)))
                self.hours_to[line] += H
        for run, waiting in self.waiting.items():
            if waiting and rng.random() < 0.7:
                cut = rng.randint(1, len(waiting))
                # Now and then one is left behind and comes after later ones.
                late = [e for e in waiting[:cut]
                        if rng.random() < LATE_SHARE and (LATE_STARTS or not e[2])]
                events += [e for e in waiting[:cut] if e not in late]
                waiting[:cut] = late
        return events, hours

    def visible(self):
        return [e for e in self.stored if e[1] <= self.now + H]

    def alarms(self, events):
        out, open_ = [], {}
        for run, at, is_start in sorted(events, key=lambda e: e[1]):
            if run[1] == 204:
                out.append(Alarm(run, [at], at))
            elif is_start:
                if run not in open_:
                    out.append(open_.setdefault(run, Alarm(run)))
                open_[run].starts.append(at)
            elif run in open_:
                open_.pop(run).end = at
        return out


async def store(session, events, hours):
    """As the updater does; the first call to the session stamps the rows."""
    if hours:
        async with update_session_factory() as other:
            await HourlyArchiveDao(other).bulk_upsert_via_copy([dict(
                period=at, volume=1.0, w_volume_dp=0.0, pressure=5.0, temperature=20.0,
                density=0.7, line_id=line) for line, at in hours], ["line_id", "period"])
    await SysArchiveDao(session).bulk_upsert_via_copy([dict(
        line_id=run[0], sys_type_id=run[1] if starts else run[1] - 128, period=at, volume=0.0)
        for run, at, starts in events], SYS_ARCHIVE_CONSTRAINT, overwrite_on="volume")


IDS = ("line_id", "alarm_id", "code")


class Memory:
    """What the phone remembers and when it sounds: the steps agreed for StateOut."""

    def __init__(self):
        self.known = {}                    # key: case, with `seen` by the person

    def look(self):
        """The person opens the list."""
        for case in self.known.values():
            case["seen"] = True

    def take(self, got):
        """The cases of this answer that sound."""
        if not got["changed"]:
            return []
        known, cases = self.known, {c["key"]: c for c in got["cases"]}
        assert len(cases) == len(got["cases"])

        def alike(case, other):
            return all(case[n] == other[n] for n in IDS)

        def replace_by(case, keys):
            seen = all(known[k]["seen"] for k in keys)
            for k in keys:
                del known[k]
            known[case["key"]] = case | {"seen": seen}

        # 1. Known keys: the state is updated, no sound.
        for key in cases.keys() & known.keys():
            known[key] |= cases[key]
        # 2. A case that holds the start of a known one is that alarm.
        for key, case in cases.items():
            held = [k for k, c in known.items()
                    if k != key and alike(c, case) and case["start"] <= c["start"]
                    and (case["ongoing"] or c["start"] < case["end"])]
            if held:
                replace_by(case, held + [key] * (key in known))
        # 3. Known as going on and not in the answer. In a first answer nothing
        # is new, so there a later start says nothing about its being the same.
        for key in [k for k, c in known.items() if c["ongoing"] and k not in cases]:
            moved = [c for c in cases.values()
                     if not got["first"] and alike(c, known[key]) and c["ongoing"]
                     and not c["is_new"] and c["start"] > known[key]["start"]]
            if moved:
                [case] = moved
                replace_by(case, [key] + [case["key"]] * (case["key"] in known))
            else:
                del known[key]
        # 4. An unknown case that begins inside a known one, as that one is now.
        after, sounds = dict(known), []
        for key, case in cases.items():
            if key in after:
                continue
            same = [k for k, c in after.items()
                    if alike(c, case) and c["start"] <= case["start"]
                    and (c["ongoing"] or case["start"] < c["end"])]
            for k in same:
                known[k] |= {n: case[n] for n in ("end", "ongoing", "duration_s")}
            # 5. What is left.
            if not same:
                known[key] = case | {"seen": False}
                if case["is_new"]:
                    sounds.append(case)
        return sounds

    @property
    def ongoing(self):
        return [c for c in self.known.values() if c["ongoing"]]


def start_of(case):
    return datetime.fromisoformat(case["start"])


class Phone:
    def __init__(self, client, plant):
        self.client, self.plant = client, plant
        self.next = None
        self.lines = set()
        self.memory = Memory()
        # What the person has heard of, sounded or there at the first look:
        # {(run, start)}. An alarm is heard of if any of its starts is here.
        self.heard = set()
        self.gone = set()                  # heard of once, then out of the window
        self.before = set()                # events visible at the previous check
        self.lines_before = set()
        self.window = None                 # of the previous check
        self.unsure = set()                # keys whose line was not followed for a while
        # {(run, late start): starts heard of that it was taken for one alarm with}
        self.joined = {}
        self.seen = set()                  # like `heard`: what the person looked at
        self.sounds = self.double = self.delayed = self.checks = 0

    async def follow(self, lines):
        self.unsure |= {k for k, c in self.memory.known.items() if c["line_id"] not in lines}
        self.seen = {(run, s) for run, s in self.seen if run[0] in lines}
        self.lines = set(lines)
        await put(self.client, scope={"line_ids": sorted(lines)})

    async def hour_passes(self):
        async with async_session_factory() as session:
            for table in ("sys_archive", "hourly_archive"):
                await session.execute(text(
                    f"UPDATE {table} SET created_at = created_at - interval '1 hour'"))
            await session.commit()
        if self.next is None:
            return
        marker = Marker.decode(self.next)
        self.next = replace(marker, moment=marker.moment - H).encode()

    async def read_again(self):
        """{(line, period)} that this check reads as new though the previous one
        had them: their import was open then, or had just ended."""
        async with async_session_factory() as session:
            rows = await session.execute(
                text("SELECT line_id, period, sys_type_id FROM sys_archive WHERE created_at > :at"),
                {"at": Marker.decode(self.next).moment})
            new = {(line, period, code) for line, period, code in rows}
        return {(run, at) for run, at, is_start in self.before
                if is_start and (run[0], at, run[1]) in new}

    def may_sound_twice(self, alarm, window, again):
        """The accepted limit and nothing wider: it goes on and repeated its
        start, the start it was known by left the window since the previous
        check, and that start is read for the second time."""
        shown = [s for s in alarm.starts
                 if s >= self.window and (alarm.run, s, True) in self.before]
        return (alarm.end is None and len(alarm.starts) > 1 and bool(shown)
                and shown[0] < window and (alarm.run, shown[0]) in again)

    def look(self):
        self.memory.look()
        self.seen = {((c["line_id"], c["code"]), start_of(c))
                     for c in self.memory.known.values()}

    def was_delayed(self, alarm, visible):
        """The accepted exception: a late start came without its own end and was
        taken for one alarm with this one, already heard of. Now that end has
        come, and they are two: this is the sound the late one never made."""
        for (run, late), heard in self.joined.items():
            if run == alarm.run and heard & set(alarm.starts) and any(
                    e not in self.before and e[0] == run and not e[2]
                    and late < e[1] <= alarm.starts[0] for e in visible):
                del self.joined[run, late]
                return True
        return False

    async def check(self):
        plant, first = self.plant, self.next is None
        again = set() if first else await self.read_again()
        got = await get(self.client, "state", **({} if first else {"since": self.next}))
        self.next = got["next"]
        self.checks += 1
        three = await get(self.client, "summary", period="3d")
        if three["window_from"] is None:
            return
        window = datetime.fromisoformat(three["window_from"])
        visible = plant.visible()
        alarms = [a for a in plant.alarms(visible) if a.run[0] in self.lines]
        sounds = self.memory.take(got)
        assert not (first and sounds)

        def lived(case):
            [found] = [a for a in alarms if a.run == (case["line_id"], case["code"])
                       and start_of(case) in a.starts]
            return found

        def is_heard(alarm):
            return any((alarm.run, s) in self.heard for s in alarm.starts)

        # ── nothing twice ──
        for case in sounds:
            alarm = lived(case)
            self.sounds += 1
            if is_heard(alarm):
                if self.was_delayed(alarm, visible):
                    self.delayed += 1
                else:
                    assert self.may_sound_twice(alarm, window, again), f"twice: {case}, {alarm}"
                    self.double += 1
                self.seen -= {(alarm.run, s) for s in alarm.starts}
            self.heard.add((alarm.run, start_of(case)))
        # ── what was there when the line was not followed is not news ──
        for a in alarms:
            if first or a.run[0] not in self.lines_before and any(
                    (a.run, s, True) in self.before for s in a.starts):
                self.heard.add((a.run, a.starts[0]))
        # An alarm heard of goes by its first start in the window from now on.
        for a in alarms:
            name = next((s for s in a.starts if s >= window), None)
            if name is None or not is_heard(a) or (a.run, name) in self.heard:
                continue
            later = {s for s in a.starts if s > name and (a.run, s) in self.heard}
            if later and (a.run, name, True) not in self.before:
                self.joined[a.run, name] = later
            self.heard.add((a.run, name))
            if any((a.run, s) in self.seen for s in a.starts):
                self.seen.add((a.run, name))

        # ── nothing lost ──
        for a in alarms:
            if a.starts[-1] >= window:
                # The as-of time can step back by up to an hour: hours arrive and
                # an event of the unfinished hour is no longer the anchor.
                if all((a.run, s, True) in self.before for s in a.starts):
                    self.heard |= {(a.run, s) for s in a.starts} & self.gone
                assert is_heard(a), f"never announced: {a}"
            else:
                # Not tracked any more; should the device repeat it, it is news.
                left = {(a.run, s) for s in a.starts} & self.heard
                self.heard -= left
                self.gone |= left
                # The phone drops what goes on; what is over stays in its list.
                kept = {((c["line_id"], c["code"]), start_of(c))
                        for c in self.memory.known.values()}
                self.seen -= left - kept

        # ── the same picture as the summary and as the plant ──
        real = [a for a in alarms if a.end is None and a.starts[-1] >= window]
        shown = sorted((c["line_id"], c["code"]) for c in self.memory.ongoing)
        assert shown == sorted(a.run for a in real)
        table = {(r["line_id"], a["id"]) for a in three["alarms"] for r in a["lines"]
                 if r["ongoing"]}
        assert table == {(a.run[0], plant.alarm_of[a.run]) for a in real}
        if got["changed"]:
            assert {c["key"] for c in got["cases"] if c["ongoing"]} == {
                f"{a.run[0]}:{plant.alarm_of[a.run]}:{a.run[1]}:"
                f"{min(s for s in a.starts if s >= window).isoformat()}" for a in real}

        # ── the end reaches the phone ──
        for a in alarms:
            mine = [c for k, c in self.memory.known.items() if k not in self.unsure
                    and (c["line_id"], c["code"]) == a.run and start_of(c) in a.starts]
            if a.starts[-1] >= window:
                for case in mine:
                    assert case["seen"] == any((a.run, s) in self.seen for s in a.starts), (
                        case, a)
                    assert case["end"] == (a.end and a.end.isoformat()), (case, a)
        self.before, self.lines_before, self.window = set(visible), set(self.lines), window


@pytest.mark.parametrize("seed", SEEDS)
async def test_phone(  # noqa: F811
    viewer_client, world, monkeypatch, record_property, seed
):
    rng = random.Random(seed)
    extra = await save(*(Line(line=n, name=f"x{n}", meter=False, gas_volume_calc_id=world.calc1)
                         for n in (2, 3)))
    lines = [world.line1, world.line2, *extra]
    # Every third run crosses the night of 28.03.2027.
    start = datetime(2027, 3, 26, 9, 20) if seed % 3 == 2 else datetime(2026, 12, 20, 9, 20)
    plant = Plant(world, lines, rng, start)
    monkeypatch.setattr(notify_service, "plant_now", lambda: plant.now)
    phone = Phone(viewer_client, plant)
    await phone.follow(lines)

    for step in range(STEPS):
        plant.live(rng.choice((0.3, 1, 1, 2, 5, 14)))
        for _ in range(rng.choice((1, 1, 2))):
            events, hours = plant.next_import()
            async with update_session_factory() as session:
                if events and phone.next and step % 10 == 5:
                    # The import has begun, the phone checks before it commits.
                    await session.execute(text("SELECT 1"))
                    await asyncio.sleep(1.1)
                    await phone.check()
                if events or hours:
                    await store(session, events, hours)
                plant.stored += events
        if rng.random() < 0.15:
            await phone.follow(rng.sample(lines, rng.randint(1, 4)))
        # What came within a second before the first check would be news at the
        # second one.
        if phone.next is None or rng.random() < 0.7:
            await phone.hour_passes()
        if rng.random() < 0.8:
            await phone.check()
            if rng.random() < 0.3:
                await phone.check()
            if rng.random() < 0.3:
                phone.look()
    assert phone.sounds
    for name in ("checks", "sounds", "double", "delayed"):
        record_property(name, getattr(phone, name))
