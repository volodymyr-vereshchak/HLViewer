"""Starts and ends of alarms paired into cases."""
from datetime import datetime, timedelta

import pytest

from backend.db.dao.notify_dao import NotifyEvent
from backend.services.alarm_cases import merged_seconds, pair

T0 = datetime(2026, 12, 21, 10)
EDGE = T0 - timedelta(hours=5)
UNTIL = T0 + timedelta(hours=2)


def event(code, minutes=0, line=1, start_code=None, has_end=True, at=None):
    """`code` alone is a start; with `start_code` it is that one's end."""
    return NotifyEvent(
        line_id=line, alarm_id=7, period=at or T0 + timedelta(minutes=minutes), created_at=T0,
        sys_type_id=code, start_code=code if start_code is None else start_code,
        is_start=start_code is None, has_end=has_end, name=f"n{code}",
        start_name=f"n{code if start_code is None else start_code}")


def end(start_code, minutes=0, **kw):
    return event(start_code - 128, minutes, start_code=start_code, **kw)


def cases(*events, window=EDGE, until=UNTIL):
    return pair(events, window, {1: until, 2: until})


def shape(found):
    return [(c.code, c.ongoing, c.duration_s) for c in found]


@pytest.mark.parametrize("code", [151, 384, 128])
def test_start_and_end(code):
    """384/256 and 128/0 too: the low byte of their end is 0."""
    [case] = cases(event(code), end(code, 5))
    assert shape([case]) == [(code, False, 300)]
    assert (case.start, case.end) == (T0, T0 + timedelta(minutes=5))


def test_ongoing_is_counted_to_the_lines_data():
    assert shape(cases(event(151))) == [(151, True, 7200)]


def test_a_line_whose_data_are_not_known_yet():
    found = pair([event(151, line=3), event(151, 10, line=3)], EDGE, {1: UNTIL})
    assert shape(found) == [(151, True, 0), (151, True, 0)]


def test_lines_and_codes_do_not_mix():
    found = cases(event(151), end(151, 1, line=2), end(153, 2))
    assert [(c.line_id, c.code, c.ongoing) for c in found] == [
        (1, 151, True), (2, 151, False), (1, 153, False)]


def test_an_end_closes_every_repeated_start():
    found = cases(event(151), event(151, 10), end(151, 30))
    assert shape(found) == [(151, False, 1800), (151, False, 1200)]
    assert merged_seconds(found) == 1800


def test_end_without_a_start_began_before_the_window():
    [case] = cases(end(151, 30))
    assert (case.start, case.ongoing, case.duration_s) == (None, False, int(5.5 * 3600))


def test_repeated_end_adds_nothing():
    assert shape(cases(event(151), end(151, 1), end(151, 2))) == [(151, False, 60)]


def test_event_without_an_end_is_over_at_once():
    found = cases(event(204, has_end=False), event(204, 1, has_end=False))
    assert shape(found) == [(204, False, None)] * 2
    assert merged_seconds(found) is None


def test_overlaps_are_counted_once():
    found = cases(event(151), event(153, 5), end(151, 10), end(153, 20),
                  event(151, 60), end(151, 61))
    assert merged_seconds(found) == 21 * 60


class TestClockChange:
    """25.10.2026: 04:00 becomes 03:00, so 03:00-04:00 comes twice."""

    def at(self, hour, minute=0):
        return datetime(2026, 10, 25, hour, minute)

    def run(self, *events):
        return cases(*events, window=datetime(2026, 10, 24), until=self.at(12))

    def test_duration_is_real_time(self):
        [case] = self.run(event(151, at=self.at(2)), end(151, at=self.at(5)))
        assert case.duration_s == 4 * 3600

    def test_end_in_the_second_pass_sorts_before_its_start(self):
        [case] = self.run(end(151, at=self.at(3, 10)), event(151, at=self.at(3, 50)))
        assert (case.start, case.end, case.ongoing, case.duration_s) == (
            self.at(3, 50), self.at(3, 10), False, 20 * 60)

    def test_early_end_is_not_taken_from_an_alarm_that_has_its_own(self):
        """03:05 ends what began before the window, 03:30-03:45 is another."""
        first, second = self.run(
            end(151, at=self.at(3, 5)), event(151, at=self.at(3, 30)),
            end(151, at=self.at(3, 45)))
        assert (first.start, first.end) == (None, self.at(3, 5))
        assert (second.start, second.end, second.duration_s) == (
            self.at(3, 30), self.at(3, 45), 15 * 60)

    def test_early_end_goes_before_a_start_of_later(self):
        """What the second pass ended does not run into the next alarm."""
        first, second = self.run(
            end(151, at=self.at(3, 10)), event(151, at=self.at(3, 50)),
            event(151, at=self.at(8)), end(151, at=self.at(9)))
        assert (first.end, first.duration_s) == (self.at(3, 10), 20 * 60)
        assert (second.run, second.duration_s) == ([second], 3600)


def test_the_first_start_knows_the_whole_run():
    first, second, other, single, later = cases(
        event(151), event(151, 10), event(153, 20), event(204, 25, has_end=False),
        end(151, 30), event(151, 40))
    assert [c.run for c in (first, second, other, single, later)] == [
        [first, second], [], [other], [single], [later]]
