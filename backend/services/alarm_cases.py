"""Starts and ends of alarms made into cases. No database here.

The rules follow the desktop accidents report (`accidentsCalculator.ts`).
Where they differ:

* An end closes EVERY open start of its code on the line. The report closes the
  oldest one only, and a start the device repeated stays open for ever: harmless
  in a table, a false «триває» in a notification.
* An end with nothing open means "began before the window" only when it is the
  first event of its code. The report says so of any such end, and one that is
  merely repeated then stretches back to the window's edge.
* What has an end is told by the preset, not by ranges of codes.

Times are the plant's wall clock. Durations are of real time, as in the report:
a night when the clocks change is an hour longer or shorter.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from backend.db.dao.notify_dao import NotifyEvent

PLANT_ZONE = ZoneInfo("Europe/Kyiv")
# Unclosed alarms are looked for this far back, constants included.
WINDOW = timedelta(days=3)


def plant_now() -> datetime:
    return datetime.now(PLANT_ZONE).replace(tzinfo=None)


def instant(moment: datetime, second_pass: bool = False) -> float:
    """Epoch seconds of a wall clock moment. `second_pass`: of the two hours
    that share a name in autumn, the later one."""
    return moment.replace(tzinfo=PLANT_ZONE, fold=int(second_pass)).timestamp()


def _twice(moment: datetime) -> bool:
    """The clock showed this moment twice (the night summer time ends)."""
    return instant(moment) < instant(moment, second_pass=True)


@dataclass(slots=True, eq=False)
class Case:
    line_id: int
    alarm_id: int
    code: int                             # the start code
    name: str
    start: Optional[datetime]             # None: before the window
    end: Optional[datetime]               # None: still going on
    began: float                          # epoch seconds, for durations
    ended: float
    instant: bool = False                 # the device never reports an end
    start_created: Optional[datetime] = None
    end_created: Optional[datetime] = None
    # On the first start of an alarm: its cases in order, this one included. A
    # start the device repeated counts as a case of its own, as in the report.
    run: list["Case"] = field(default_factory=list, repr=False)

    @property
    def ongoing(self) -> bool:
        return self.end is None

    @property
    def duration_s(self) -> Optional[int]:
        return None if self.instant else max(0, round(self.ended - self.began))


def pair(
    events: Iterable[NotifyEvent],
    window_from: datetime,
    data_until: dict[int, datetime],
) -> list[Case]:
    """`events` as NotifyDao.get_events returns them. An alarm that is still
    going on is counted to its line's `data_until`, or to its own start if the
    line has none: its very first import may commit after that was read."""
    edge = instant(window_from)
    cases: list[Case] = []
    open_: dict[tuple[int, int], list[Case]] = {}
    seen: set[tuple[int, int]] = set()
    # Ends that closed nothing, from the hour the clock shows twice.
    early: dict[tuple[int, int], tuple[NotifyEvent, Optional[Case]]] = {}

    def settle(key: tuple[int, int]) -> None:
        """03:50 and then 03:10 of the second pass: the archive sorts the end
        first. Only for a start that no later end closed."""
        end, orphan = early.pop(key, (None, None))
        started = open_.get(key)
        if end is None or not started or not _twice(started[0].start):
            return
        for case in open_.pop(key):
            _close(case, end, second_pass=True)
        if orphan is not None:
            cases.remove(orphan)

    for e in events:
        key = (e.line_id, e.start_code)
        at = instant(e.period)
        if e.is_start:
            if key in early and not _twice(e.period):
                settle(key)
            case = Case(
                line_id=e.line_id, alarm_id=e.alarm_id, code=e.start_code,
                name=e.start_name, start=e.period, end=None, began=at, ended=at,
                instant=not e.has_end, start_created=e.created_at)
            cases.append(case)
            if not e.has_end:
                case.end, case.run = e.period, [case]
            elif started := open_.get(key):
                started.append(case)
            else:
                open_[key] = case.run = [case]
        else:
            started = open_.pop(key, None)
            if started:
                early.pop(key, None)
                for case in started:
                    _close(case, e)
            else:
                orphan = None
                if key not in seen:
                    orphan = Case(
                        line_id=e.line_id, alarm_id=e.alarm_id, code=e.start_code,
                        name=e.start_name, start=None, end=e.period,
                        began=min(edge, at), ended=at, end_created=e.created_at)
                    cases.append(orphan)
                if _twice(e.period):
                    early[key] = (e, orphan)
        seen.add(key)

    for key in list(early):
        settle(key)
    for left in open_.values():
        for case in left:
            case.ended = max(case.began, instant(data_until.get(case.line_id, case.start)))
    return cases


def _close(case: Case, end: NotifyEvent, second_pass: bool = False) -> None:
    case.end, case.end_created = end.period, end.created_at
    case.ended = max(case.began, instant(end.period, second_pass))


def merged_seconds(cases: Iterable[Case]) -> Optional[int]:
    """Time covered by the cases, overlaps counted once. None if none of them
    has a duration."""
    spans = sorted((c.began, c.ended) for c in cases if not c.instant)
    if not spans:
        return None
    total, (start, end) = 0.0, spans[0]
    for a, b in spans[1:]:
        if a > end:
            total += end - start
            start, end = a, b
        else:
            end = max(end, b)
    return round(total + end - start)


def in_period(case: Case, since: datetime) -> bool:
    """Whether any part of the case falls after `since`."""
    return case.ongoing or case.end >= since

