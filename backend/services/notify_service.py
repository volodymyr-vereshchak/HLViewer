"""Alarm notifications: settings, summary, cases and the phone's check.

Design: docs/design/alarm-notifications-v1.md, one folder above this repository.

Times. `period` is the plant's wall clock; `created_at` is the database's clock
in the database's zone. The two are never compared: what is "new" and what is
"the last update" is decided among `created_at` alone, where an alarm lies in
time among `period` alone.

The anchor. Everything runs back from the AS-OF time: the end of the newest hour
the archives of the lines in question hold, or their newest event when the hours
stopped and the events go on. Not from the clock: when the data lag by days, the
last three days of DATA are still shown.

The last update. Each line's own newest import, for the lines whose import is
less than UPDATE_SPREAD older than the newest one among the lines in question.
So branches imported at 14:18 and 14:40 are both "the last update", while the
import of an hour before is not; an import for somebody else's branch changes
nothing, and a line that stopped yesterday does not bring yesterday's alarms
along. `update_job` could not tell: it remembers one run only and not whom that
run brought data.
"""
import base64
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.dao.lumg_dao import LumgDao
from backend.db.dao.notify_dao import ONE_IMPORT, NotifyDao, NotifyEvent, NotifyLine
from backend.db.dao.sys_archive_dao import SysArchiveDao
from backend.db.models.notify_model import NotifyAlarmRead, NotifyScope
from backend.services.alarm_cases import (
    PLANT_ZONE, WINDOW, Case, in_period, merged_seconds, pair, plant_now,
)

Period = Literal["last", "24h", "3d"]
Whose = Literal["mine", "all"]

HOUR = timedelta(hours=1)
UPDATE_SPREAD = timedelta(minutes=40)

MAX_ID = 2 ** 63 - 1
Id = Annotated[int, Field(ge=1, le=MAX_ID)]
Ids = Annotated[list[Id], Field(max_length=20_000)]


class NotAllowed(ValueError):
    """A choice names something that does not exist or is not the user's."""


# ─── Shapes ───────────────────────────────────────────────────────────────────


class ScopeIn(BaseModel):
    # A misspelt key would otherwise silently clear that part of the choice.
    model_config = ConfigDict(extra="forbid")

    branch_ids: Ids = []
    lumg_ids: Ids = []
    line_ids: Ids = []


class SettingsIn(BaseModel):
    """What is left out stays as it was; what is sent replaces the old choice."""

    model_config = ConfigDict(extra="forbid")

    alarm_ids: Optional[Ids] = None
    scope: Optional[ScopeIn] = None


class AlarmName(BaseModel):
    id: int
    name_uk: str
    name_ru: str


class AlarmChoice(AlarmName):
    description_uk: Optional[str]
    description_ru: Optional[str]
    default_on: bool


class SettingsOut(BaseModel):
    alarms_configured: bool
    scope_configured: bool
    alarm_ids: list[int]
    scope: NotifyScope
    lines_total: int
    alarms: list[AlarmChoice]


class LineName(BaseModel):
    line_id: int
    line_name: str
    calc_name: str
    lumg_id: int
    lumg_name: str
    branch_id: int
    branch_name: str


class UpdateOut(BaseModel):
    at: datetime
    hours_from: datetime
    hours_to: datetime


class Span(BaseModel):
    period: Period
    scope: Whose
    as_of: Optional[datetime]
    window_from: Optional[datetime]
    period_from: Optional[datetime]
    period_to: Optional[datetime]
    update: Optional[UpdateOut]


class Totals(BaseModel):
    count: int
    total_s: Optional[int]
    ongoing: bool


class LineRow(LineName, Totals):
    first_start: Optional[datetime]
    before_window: bool
    last_end: Optional[datetime]
    data_until: datetime


class AlarmRow(AlarmName, Totals):
    lines: list[LineRow]


class SummaryOut(Span):
    lines_total: int
    lines_with_alarms: int
    lines_ongoing: int
    alarms: list[AlarmRow]


class CaseOut(BaseModel):
    key: str
    code: int
    name: str
    start: Optional[datetime]
    before_window: bool
    end: Optional[datetime]
    ongoing: bool
    duration_s: Optional[int]


class CasesOut(Span, Totals):
    alarm: AlarmName
    line: LineName
    data_until: Optional[datetime]
    longest_s: Optional[int]
    event_names: list[str]
    total: int
    items: list[CaseOut]


class StateCase(CaseOut):
    """One alarm, however often the device repeated its start: `key` and `start`
    are those of its first start in the window; one that ended since the last
    check keeps the start it had then. `is_new`: not told of before, as far as
    the server can know; see StateOut for what the phone does."""

    alarm_id: int
    line_id: int
    is_new: bool
    in_last_update: bool


class StateSame(BaseModel):
    changed: Literal[False] = False
    next: str


class StateOut(BaseModel):
    """What the phone does with an answer, in this order.

    1. `cases` holds every alarm that is going on, every new one, and every one
       that ended or whose times changed since the last check. A case whose
       `key` is known never sounds again, whatever `is_new` says, but its state
       MUST be updated: `end`, `duration_s`, `ongoing`.
    2. If a case of the same line_id, alarm_id and code contains the start of a
       known one (case start <= known start, and the case is ongoing or known
       start < case end), it IS that alarm. It replaces the known one, all of
       them if there are several, keeps the seen flag and does not sound, even
       with `is_new: true`. If it replaces several, it counts as seen only if
       all of them were seen. Do this before anything is dropped.
    3. An alarm known as ongoing that is not in `cases`: if `first` is false and
       `cases` has an ongoing case of the same line_id, alarm_id and code with a
       later start and `is_new: false`, the alarm goes on under that key: replace
       the known one and keep its seen flag. Otherwise drop it: it is older than
       three days or no longer followed. With `changed: false` everything stays
       as it was.
    4. A case with an unknown key is the same alarm as a known one of the same
       line_id, alarm_id and code if it starts inside that one as it is AFTER
       steps 1 to 3: known start <= start, and start < known end or the known
       one is still ongoing. Update the known one, no sound. A start equal to
       the known end is a new alarm.
    5. What is left sounds if `is_new`, and is only remembered if not.
    6. Save `next` together with the updated list, and only after the
       notification is posted. After a failure ask again with the old `next`.
    7. Seen or dismissed is a flag of a known alarm, not a deletion. Keep the
       alarms that are over for at least 7 days.

    Known limits:
    - In the hour that comes twice in autumn the wall clock cannot always tell
      an alarm that is over from one that is going on. A new alarm of the second
      pass may be merged with one already announced and stay silent.
    - The rules assume that events of one code arrive in chronological order, as
      the devices' archives deliver them. If an end and a start inside an alarm
      that is already over came late, after its first start had left the window,
      the second alarm would stay silent."""

    changed: Literal[True] = True
    first: bool
    next: str
    as_of: Optional[datetime]
    update_at: Optional[datetime]
    lines_total: int
    alarms: list[AlarmName]
    lines: list[LineName]
    cases: list[StateCase]


# ─── The caller and their choice ──────────────────────────────────────────────


@dataclass(frozen=True)
class Viewer:
    """Who asks and what they may see, read anew on every request.
    None = no restriction, [] = nothing."""

    user_id: int
    branch_ids: Optional[list[int]]
    line_ids: Optional[list[int]]


async def _permitted(session: AsyncSession, who: Viewer, scope: NotifyScope) -> NotifyScope:
    """The part of a choice that is the user's to see."""
    if who.branch_ids is None or who.line_ids is None:
        return scope
    branches, lines = set(who.branch_ids), set(who.line_ids)
    lumgs = set()
    if scope.lumg_ids:
        lumgs = {u.id for u in await LumgDao(session).get_all() if u.branch_id in branches}
    return NotifyScope(
        branch_ids=[i for i in scope.branch_ids if i in branches],
        lumg_ids=[i for i in scope.lumg_ids if i in lumgs],
        line_ids=[i for i in scope.line_ids if i in lines],
    )


async def read_settings(session: AsyncSession, who: Viewer) -> SettingsOut:
    dao = NotifyDao(session)
    saved = await dao.get_settings(who.user_id)
    return SettingsOut(
        alarms_configured=saved.alarms_configured,
        scope_configured=saved.scope_configured,
        alarm_ids=saved.alarm_ids,
        # Rights may have been taken away since it was saved.
        scope=await _permitted(session, who, saved.scope),
        lines_total=len(await dao.resolve_line_ids(who.user_id, who.line_ids)),
        alarms=[AlarmChoice(**a.model_dump(include=set(AlarmChoice.model_fields)))
                for a in await dao.list_alarms(active_only=True)],
    )


async def save_settings(session: AsyncSession, who: Viewer, data: SettingsIn) -> SettingsOut:
    """Raises NotAllowed, and DatabaseIntegrityError for an id that is gone."""
    dao = NotifyDao(session)
    if data.alarm_ids is not None:
        active = {a.id for a in await dao.list_alarms(active_only=True)}
        if not active.issuperset(data.alarm_ids):
            raise NotAllowed("Вибраної аварії немає в переліку. Оновіть сторінку")
    scope = None
    if data.scope is not None:
        scope = NotifyScope(**data.scope.model_dump())
        if await _permitted(session, who, scope) != scope:
            raise NotAllowed(
                "Вибраної філії, ЛУМГ або лінії не існує чи вона вам недоступна. "
                "Оновіть сторінку")
    await dao.replace_settings(who.user_id, data.alarm_ids, scope)
    return await read_settings(session, who)


@dataclass(frozen=True)
class Selection:
    alarms: list[NotifyAlarmRead]
    lines: dict[int, NotifyLine]

    @property
    def alarm_ids(self) -> list[int]:
        return [a.id for a in self.alarms]

    @property
    def line_ids(self) -> list[int]:
        return sorted(self.lines)


async def _select(session: AsyncSession, who: Viewer, whose: Whose) -> Selection:
    """`all` is every alarm of the preset on every line the user may see."""
    dao = NotifyDao(session)
    alarms = await dao.list_alarms(active_only=True)
    if whose == "all":
        return Selection(alarms, await dao.get_line_names(who.line_ids))
    chosen = set((await dao.get_settings(who.user_id)).alarm_ids)
    lines = await dao.resolve_line_ids(who.user_id, who.line_ids)
    return Selection([a for a in alarms if a.id in chosen], await dao.get_line_names(lines))


# ─── The anchor and the last update ───────────────────────────────────────────


@dataclass
class Frame:
    as_of: datetime
    data_until: dict[int, datetime]
    imported: dict[int, datetime]          # line in the window: its newest import
    first: dict[int, datetime]             # line: the oldest record of that import

    @property
    def window_from(self) -> datetime:
        return self.as_of - WINDOW

    @property
    def updated(self) -> datetime:
        return max(self.imported.values())

    @property
    def fresh(self) -> dict[int, datetime]:
        """The lines of the last update, each with where its import begins."""
        since = self.updated - UPDATE_SPREAD
        return {line: at - ONE_IMPORT for line, at in self.imported.items() if at > since}


async def _frame(
    session: AsyncSession, line_ids: list[int], now: datetime, look_back: timedelta = WINDOW,
) -> Optional[Frame]:
    """None: these lines have no data at all. `look_back`: how far to look for
    the hours of the last update.

    A device whose clock ran away to the future must not move the anchor, hence
    nothing after `now` counts here."""
    last = await NotifyDao(session).get_last_data(line_ids, now, look_back)
    if not last:
        return None
    # An hour is stamped with its beginning and written at its end.
    until = {i: d.last_period + (HOUR if d.hourly else timedelta(0)) for i, d in last.items()}
    imported = {i: d.created_at for i, d in last.items()}
    first = {i: d.first_period for i, d in last.items()}

    async def newest_events(lines: list[int], since: datetime, to: datetime) -> list:
        """Of any code: what a line's data reach to must not depend on which
        alarms were asked for."""
        rows = await SysArchiveDao(session).get_last_per_line_ids(to, lines, since)
        return [r for r in rows if r.period >= until.get(r.line_id, r.period)]

    async def follow(lines: list[int], since: datetime) -> None:
        """The hours of a line may stop while its events go on."""
        for r in await newest_events(lines, since, now):
            i = r.line_id
            until[i] = r.period
            if r.created_at > imported[i] + ONE_IMPORT:
                first[i] = r.period
            imported[i] = max(imported[i], r.created_at)

    as_of = max(until.values())
    await follow(list(until), as_of)
    # Events of the hour not finished yet are ordinary and move nothing.
    if (newest := max(until.values())) > as_of + HOUR:
        as_of = newest
    if late := [i for i, at in until.items() if at < as_of]:
        await follow(late, max(as_of - WINDOW, min(until[i] for i in late)))
    imported = {i: at for i, at in imported.items() if until[i] >= as_of - WINDOW}
    # A clock slightly ahead: its line's data reach further, nothing else moves.
    for r in await newest_events(line_ids, now, _until(now)):
        until[r.line_id] = r.period
    return Frame(as_of=as_of, data_until=until, first=first, imported=imported)


async def _plant_time(session: AsyncSession, created_at: datetime) -> datetime:
    """A `created_at` on the plant's clock, for showing only. The zone it was
    written in is the server's own setting, which every connection is told."""
    raw = await (await session.connection()).get_raw_connection()
    zone = raw.driver_connection.get_settings().TimeZone
    at = created_at.replace(microsecond=0, tzinfo=ZoneInfo(zone))
    return at.astimezone(PLANT_ZONE).replace(tzinfo=None)


async def _update(session: AsyncSession, frame: Frame) -> UpdateOut:
    """When the last update came and the hours it brought, within the window."""
    fresh = frame.fresh
    start = max(min(frame.first[i] for i in fresh), frame.window_from)
    end = min(frame.as_of, max(frame.data_until[i] for i in fresh))
    return UpdateOut(
        at=await _plant_time(session, frame.updated),
        # Only events may have come, of the hour after the as-of time.
        hours_from=min(end, start.replace(minute=0, second=0, microsecond=0)),
        hours_to=end)


def _arrived(case: Case, fresh: dict[int, datetime]) -> bool:
    """The last update brought the start or the end of the case."""
    since = fresh.get(case.line_id)
    return since is not None and any(
        at is not None and at > since for at in (case.start_created, case.end_created))


# ─── Summary and cases ────────────────────────────────────────────────────────


def _until(now: datetime) -> datetime:
    """Up to where events are read: a device may be an hour ahead, on summer
    time in winter, but not a year."""
    return now + HOUR


async def _cases(
    session: AsyncSession, frame: Frame, line_ids: list[int], alarm_ids: list[int],
    period: Period, now: datetime,
) -> list[Case]:
    events = await NotifyDao(session).get_events(
        line_ids, alarm_ids, frame.window_from, _until(now))
    cases = pair(events, frame.window_from, frame.data_until)
    if period == "24h":
        return [c for c in cases if in_period(c, frame.as_of - timedelta(days=1))]
    if period == "last":
        fresh = frame.fresh
        return [c for c in cases if c.ongoing or _arrived(c, fresh)]
    return cases


async def _span(
    session: AsyncSession, frame: Optional[Frame], period: Period, whose: Whose
) -> Span:
    if frame is None:
        return Span(period=period, scope=whose, as_of=None, window_from=None,
                    period_from=None, period_to=None, update=None)
    update = await _update(session, frame)
    since, until = {
        "last": (update.hours_from, update.hours_to),
        "24h": (frame.as_of - timedelta(days=1), frame.as_of),
        "3d": (frame.window_from, frame.as_of),
    }[period]
    return Span(period=period, scope=whose, as_of=frame.as_of, window_from=frame.window_from,
                period_from=since, period_to=until, update=update)


def _line_name(line: NotifyLine) -> dict:
    return {name: getattr(line, name) for name in LineName.model_fields}


def _alarm_name(alarm: NotifyAlarmRead) -> dict:
    return alarm.model_dump(include=set(AlarmName.model_fields))


def _data_until(frame: Frame, line_id: int, cases: list[Case]) -> Optional[datetime]:
    """A line whose very first import committed after the frame was made is not
    in it: then the last time its own cases know of."""
    return frame.data_until.get(line_id) or max(
        (at for c in cases for at in (c.start, c.end) if at), default=None)


def _line_row(line: NotifyLine, cases: list[Case], frame: Frame) -> LineRow:
    ongoing = any(c.ongoing for c in cases)
    before = any(c.start is None for c in cases)
    return LineRow(
        **_line_name(line), count=len(cases), total_s=merged_seconds(cases), ongoing=ongoing,
        first_start=None if before else min(c.start for c in cases), before_window=before,
        last_end=None if ongoing else max(c.end for c in cases),
        data_until=_data_until(frame, line.line_id, cases))


def _newest_first(cases: list[Case]) -> tuple:
    """Sort key: what is going on, then by the last end."""
    ongoing = any(c.ongoing for c in cases)
    last = max(c.began if ongoing else c.ended for c in cases if c.ongoing == ongoing)
    return not ongoing, -last


async def summary(
    session: AsyncSession, who: Viewer, period: Period, whose: Whose
) -> SummaryOut:
    now = plant_now()
    chosen = await _select(session, who, whose)
    frame = await _frame(session, chosen.line_ids, now)
    span = await _span(session, frame, period, whose)
    cases = await _cases(
        session, frame, chosen.line_ids, chosen.alarm_ids, period, now) if frame else []

    by_alarm: dict[int, dict[int, list[Case]]] = defaultdict(lambda: defaultdict(list))
    for case in cases:
        by_alarm[case.alarm_id][case.line_id].append(case)
    rows = []
    for alarm in chosen.alarms:
        if alarm.id not in by_alarm:
            continue
        groups = sorted(by_alarm[alarm.id].items(), key=lambda g: _newest_first(g[1]))
        lines = [_line_row(chosen.lines[line], group, frame) for line, group in groups]
        times = [r.total_s for r in lines if r.total_s is not None]
        rows.append((_newest_first([c for _, g in groups for c in g]), AlarmRow(
            **_alarm_name(alarm), count=sum(r.count for r in lines),
            total_s=sum(times) if times else None,
            ongoing=any(r.ongoing for r in lines), lines=lines)))
    rows.sort(key=lambda r: r[0])

    return SummaryOut(
        **dict(span),
        lines_total=len(chosen.lines),
        lines_with_alarms=len({c.line_id for c in cases}),
        lines_ongoing=len({c.line_id for c in cases if c.ongoing}),
        alarms=[row for _, row in rows],
    )


def _key(case: Case) -> str:
    start = case.start.isoformat() if case.start else f"/{case.end.isoformat()}"
    return f"{case.line_id}:{case.alarm_id}:{case.code}:{start}"


def _case_out(case: Case) -> dict:
    return dict(
        key=_key(case), code=case.code, name=case.name, start=case.start,
        before_window=case.start is None, end=case.end, ongoing=case.ongoing,
        duration_s=case.duration_s)


async def line_cases(
    session: AsyncSession, who: Viewer, line_id: int, alarm_id: int,
    period: Period, whose: Whose, skip: int, limit: int,
) -> Optional[CasesOut]:
    """Cases of one alarm on one line; None if there is no such alarm or the
    user may not see the line. The time frame is that of the summary with the
    same `period` and `whose`, so the two agree."""
    now = plant_now()
    dao = NotifyDao(session)
    if who.line_ids is not None and line_id not in who.line_ids:
        return None
    line = (await dao.get_line_names([line_id])).get(line_id)
    alarm = await dao.get_alarm(alarm_id)
    if line is None or alarm is None or not alarm.active:
        return None

    chosen = await _select(session, who, whose)
    frame = await _frame(session, sorted({line_id, *chosen.lines}), now)
    span = await _span(session, frame, period, whose)
    cases = await _cases(session, frame, [line_id], [alarm_id], period, now) if frame else []
    cases.sort(key=lambda c: (not c.ongoing, c.start is None, -c.began, -c.ended))
    return CasesOut(
        **dict(span),
        alarm=AlarmName(**_alarm_name(alarm)), line=LineName(**_line_name(line)),
        data_until=_data_until(frame, line_id, cases) if frame else None,
        count=len(cases), total_s=merged_seconds(cases),
        ongoing=any(c.ongoing for c in cases),
        longest_s=max((c.duration_s for c in cases if not c.instant), default=None),
        event_names=sorted({c.name for c in cases}),
        total=len(cases),
        items=[CaseOut(**_case_out(c)) for c in cases[skip:skip + limit]],
    )


# ─── The phone's check ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Marker:
    """What the phone carries from one check to the next, so that the server
    need not know the phone. It comes back from outside: it may only choose
    between more and less of what the user is allowed anyway."""

    moment: datetime                       # get_check_moment of that check
    choice: str                            # what was being followed
    as_of: Optional[datetime]
    expires: Optional[datetime]            # as-of time that drops an ongoing alarm
    until: datetime                        # events were read up to this period

    def encode(self) -> str:
        body = [3, self.moment.isoformat(), self.choice,
                self.as_of and self.as_of.isoformat(),
                self.expires and self.expires.isoformat(),
                self.until.isoformat()]
        raw = json.dumps(body, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def decode(cls, value: Optional[str]) -> Optional["Marker"]:
        """None for no marker and for one that is not ours or of an older
        format: the phone then starts over by itself instead of failing until
        it is reinstalled."""
        if not value or len(value) > 400:
            return None
        try:
            raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            version, moment, choice, as_of, expires, until = json.loads(raw)
            if version != 3 or not isinstance(choice, str):
                return None
            return cls(_moment(moment), choice,
                       _moment(as_of) if as_of else None,
                       _moment(expires) if expires else None,
                       _moment(until))
        except (ValueError, TypeError, RecursionError):
            return None


def _moment(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is not None or not 2000 <= at.year < 2100:
        raise ValueError(value)
    return at


def _choice(chosen: Selection) -> str:
    """Changes when the user, the admin or the user's rights change what is
    followed: alarms then come and go without any import."""
    body = [chosen.line_ids, [a.model_dump(mode="json") for a in chosen.alarms]]
    return hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]


async def state(
    session: AsyncSession, who: Viewer, since: Optional[str]
) -> StateOut | StateSame:
    """What changed since the check that gave `since`; the contract with the
    phone is in StateOut."""
    now = plant_now()
    dao = NotifyDao(session)
    chosen = await _select(session, who, "mine")
    choice = _choice(chosen)
    # Before any event is read: what is imported meanwhile belongs to the next
    # check.
    moment = await dao.get_check_moment()
    until = _until(now)
    last = Marker.decode(since)
    first = last is None
    new_since = moment if first else min(last.moment, moment)
    # A device whose clock runs ahead delivers events from beyond `until`. They
    # are new when the window reaches them, long after their import. The hour
    # more is for the night the clocks go back; a later bound is not ours.
    seen_until = until if first or last.until > until + HOUR else last.until
    until_next = max(until, seen_until)

    # Anew on every check: an as-of time taken from the marker would grow old,
    # and the window with it.
    frame = await _frame(session, chosen.line_ids, now, HOUR)
    as_of = frame.as_of if frame else None
    same_choice = not first and last.choice == choice
    dropped = not first and last.expires and (as_of is None or as_of > last.expires)
    if same_choice and not dropped and not (frame and await dao.get_events(
        chosen.line_ids, chosen.alarm_ids, frame.window_from, until,
        created_after=new_since, or_period_after=seen_until,
    )):
        return StateSame(next=Marker(
            moment, choice, as_of, last.expires, until_next).encode())

    def came(e: NotifyEvent) -> bool:
        """Since the previous check."""
        return not first and (e.created_at > new_since or e.period > seen_until)

    cases: list[Case] = []
    # The alarms as the previous check saw them, {(line, code, start): end}: made
    # again from the events it had. Only where something came since.
    told: dict[tuple, Optional[datetime]] = {}
    touched: set[tuple[int, int]] = set()
    if frame:
        # From the previous check's window: an alarm that slid out of this one
        # and ended meanwhile was announced and has to be reported as ended.
        back = frame.window_from
        if last and last.as_of:
            back = max(min(back, last.as_of - WINDOW), back - WINDOW)
        events = await dao.get_events(chosen.line_ids, chosen.alarm_ids, back, until)
        cases = pair(events, back, frame.data_until)
        touched = {(e.line_id, e.start_code) for e in events if came(e)}
        old = [e for e in events if (e.line_id, e.start_code) in touched and not came(e)]
        told = {(c.line_id, c.code, c.start): c.end
                for c in pair(old, back, frame.data_until) if c.run}

    fresh = frame.fresh if frame else {}
    out = []
    expires = None
    changed = not same_choice or bool(dropped)
    for run in (c.run for c in cases if c.run):
        case = run[0]
        name = (case.line_id, case.code, case.start)
        same = name[:2] not in touched or (name in told and told[name] == case.end)
        # One that was cut off another by an end that came late is new as well:
        # nobody was told of its own start.
        is_new = not same and not any((*name[:2], c.start) in told for c in run)
        inside = next((c for c in run if c.start >= frame.window_from), None)
        if (case.ongoing or is_new) and inside is None or same and not case.ongoing:
            continue
        if case.ongoing:
            case = inside
        if case.ongoing:
            expires = min(expires or datetime.max, case.start + WINDOW)
        changed = changed or not same
        out.append((case, StateCase(
            **_case_out(case), alarm_id=case.alarm_id, line_id=case.line_id,
            is_new=is_new, in_last_update=_arrived(case, fresh))))

    marker = Marker(moment, choice, as_of, expires, until_next).encode()
    if not changed:
        return StateSame(next=marker)

    out.sort(key=lambda o: (not o[0].ongoing, -(o[0].began if o[0].ongoing else o[0].ended)))
    found = [s for _, s in out]
    lines, alarms = {s.line_id for s in found}, {s.alarm_id for s in found}
    return StateOut(
        first=first, next=marker, as_of=as_of,
        update_at=await _plant_time(session, frame.updated) if frame else None,
        lines_total=len(chosen.lines),
        alarms=[AlarmName(**_alarm_name(a)) for a in chosen.alarms if a.id in alarms],
        lines=[LineName(**_line_name(chosen.lines[i])) for i in sorted(lines)],
        cases=found,
    )
