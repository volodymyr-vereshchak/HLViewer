"""Schedule arithmetic of the automatic weather update: the daily slot, the
hourly retries after a failed scheduled run (capped per daily cycle), and the
scheduler's "start what now?" decision."""

from datetime import datetime, timedelta

from backend.services.weather_refresh import (
    MAX_FAILED_ATTEMPTS,
    RETRY_AFTER_ERROR_SEC,
    due_run,
    next_runs,
)

HOUR = timedelta(seconds=RETRY_AFTER_ERROR_SEC)


def _st(**kw):
    base = {"auto_enabled": True, "refresh_time": "12:00", "status": "done",
            "trigger": "auto", "failed_attempts": 0,
            "started_at": None, "finished_at": None}
    base.update(kw)
    return base


#: The 12:00 slot run failed at 12:04 — first attempt of the cycle.
FAILED = {"status": "error", "failed_attempts": 1,
          "started_at": datetime(2026, 12, 6, 12, 0, 30), "finished_at": datetime(2026, 12, 6, 12, 4)}


class TestNextRunAt:
    def test_off_means_nothing_scheduled(self):
        st = _st(auto_enabled=False, **FAILED)
        assert next_runs(datetime(2026, 12, 6, 14, 0), st) == {"next_run_at": None, "next_retry_at": None}

    def test_after_todays_run_it_is_tomorrow(self):
        st = _st(started_at=datetime(2026, 12, 6, 12, 0, 30), finished_at=datetime(2026, 12, 6, 12, 3))
        out = next_runs(datetime(2026, 12, 6, 14, 0), st)
        assert out == {"next_run_at": datetime(2026, 12, 7, 12, 0), "next_retry_at": None}

    def test_before_the_slot_it_is_today(self):
        st = _st(started_at=datetime(2026, 12, 5, 12, 0, 30))
        assert next_runs(datetime(2026, 12, 6, 9, 0), st)["next_run_at"] == datetime(2026, 12, 6, 12, 0)

    def test_an_owed_slot_is_reported_as_is(self):
        # Never run: today's passed slot is still owed.
        now = datetime(2026, 12, 6, 14, 0)
        assert next_runs(now, _st())["next_run_at"] == datetime(2026, 12, 6, 12, 0)
        assert due_run(now, _st()) == "slot"


class TestNextRetryAt:
    def test_an_hour_after_the_failure(self):
        out = next_runs(datetime(2026, 12, 6, 12, 30), _st(**FAILED))
        assert out["next_retry_at"] == datetime(2026, 12, 6, 13, 4)
        assert out["next_run_at"] == datetime(2026, 12, 7, 12, 0)

    def test_none_when_the_daily_slot_comes_first(self):
        st = _st(status="error", failed_attempts=1, started_at=datetime(2026, 12, 6, 11, 30),
                 finished_at=datetime(2026, 12, 6, 11, 40))
        out = next_runs(datetime(2026, 12, 6, 11, 50), st)
        assert out == {"next_run_at": datetime(2026, 12, 6, 12, 0), "next_retry_at": None}

    def test_a_dead_run_counts_from_its_start(self):
        # read_status() turned a stale "running" into "error" and counted it;
        # finished_at is NULL.
        st = _st(status="error", failed_attempts=1, started_at=datetime(2026, 12, 6, 12, 0, 30))
        assert next_runs(datetime(2026, 12, 6, 12, 40), st)["next_retry_at"] == datetime(2026, 12, 6, 13, 0, 30)

    def test_a_manual_failure_is_not_retried(self):
        st = _st(status="error", trigger="manual", failed_attempts=0,
                 started_at=datetime(2026, 12, 6, 15, 0), finished_at=datetime(2026, 12, 6, 15, 1))
        assert next_runs(datetime(2026, 12, 6, 15, 30), st)["next_retry_at"] is None
        assert due_run(datetime(2026, 12, 6, 20, 0), st) is None

    def test_a_failed_manual_run_between_attempts_keeps_the_pending_retry(self):
        # The 12:00 attempt failed; a manual run at 12:30 failed too and
        # overwrote the row's times. The retry stays owed (the counter is
        # untouched), counted from the manual run's end.
        st = _st(status="error", trigger="manual", failed_attempts=1,
                 started_at=datetime(2026, 12, 6, 12, 30), finished_at=datetime(2026, 12, 6, 12, 32))
        assert next_runs(datetime(2026, 12, 6, 12, 40), st)["next_retry_at"] == datetime(2026, 12, 6, 13, 32)
        assert due_run(datetime(2026, 12, 6, 13, 32), st) == "retry"

    def test_a_successful_manual_run_cancels_the_pending_retry(self):
        # _finalize resets the counter on any success, so the row reads 0.
        st = _st(status="done", trigger="manual", failed_attempts=0,
                 started_at=datetime(2026, 12, 6, 12, 30), finished_at=datetime(2026, 12, 6, 12, 32))
        assert next_runs(datetime(2026, 12, 6, 12, 40), st)["next_retry_at"] is None
        assert due_run(datetime(2026, 12, 6, 20, 0), st) is None

    def test_none_after_the_last_allowed_attempt(self):
        st = _st(status="error", failed_attempts=MAX_FAILED_ATTEMPTS,
                 started_at=datetime(2026, 12, 6, 14, 4, 10), finished_at=datetime(2026, 12, 6, 14, 6))
        out = next_runs(datetime(2026, 12, 6, 16, 0), st)
        assert out == {"next_run_at": datetime(2026, 12, 7, 12, 0), "next_retry_at": None}

    def test_none_while_running_or_without_failures(self):
        for status, fails in (("running", 1), ("done", 0), ("idle", 0)):
            st = _st(status=status, failed_attempts=fails, started_at=datetime(2026, 12, 6, 12, 0, 30))
            assert next_runs(datetime(2026, 12, 6, 14, 0), st)["next_retry_at"] is None


class TestDueRun:
    def test_not_before_the_hour(self):
        assert due_run(datetime(2026, 12, 6, 13, 3), _st(**FAILED)) is None

    def test_retry_once_the_hour_has_passed(self):
        assert due_run(datetime(2026, 12, 6, 13, 4), _st(**FAILED)) == "retry"

    def test_second_retry_an_hour_after_the_first(self):
        # The retry at 13:04 failed again at 13:06 (attempt 2 of 3).
        st = _st(status="error", failed_attempts=2, started_at=datetime(2026, 12, 6, 13, 4, 10),
                 finished_at=datetime(2026, 12, 6, 13, 6))
        assert due_run(datetime(2026, 12, 6, 14, 5), st) is None
        assert due_run(datetime(2026, 12, 6, 14, 6), st) == "retry"

    def test_third_failure_waits_for_the_next_slot(self):
        st = _st(status="error", failed_attempts=3, started_at=datetime(2026, 12, 6, 14, 6, 10),
                 finished_at=datetime(2026, 12, 6, 14, 8))
        assert due_run(datetime(2026, 12, 6, 15, 9), st) is None
        assert due_run(datetime(2026, 12, 7, 11, 59), st) is None
        # The next slot is a new cycle (the scheduler resets the counter).
        assert due_run(datetime(2026, 12, 7, 12, 0), st) == "slot"

    def test_never_when_off(self):
        assert due_run(datetime(2026, 12, 6, 20, 0), _st(auto_enabled=False, **FAILED)) is None

    def test_never_while_running(self):
        st = _st(status="running", started_at=datetime(2026, 12, 5, 11, 0))
        assert due_run(datetime(2026, 12, 6, 14, 0), st) is None

    def test_success_stops_retries(self):
        st = _st(status="done", failed_attempts=0, started_at=datetime(2026, 12, 6, 13, 4, 10),
                 finished_at=datetime(2026, 12, 6, 13, 6))
        assert due_run(datetime(2026, 12, 6, 23, 0), st) is None


class TestAroundMidnight:
    def test_slot_just_after_midnight_retry_on_the_same_night(self):
        # The 00:15 slot failed at 00:20: the retry is at 01:20 that night.
        st = _st(refresh_time="00:15", status="error", failed_attempts=1,
                 started_at=datetime(2026, 12, 6, 0, 15, 20), finished_at=datetime(2026, 12, 6, 0, 20))
        out = next_runs(datetime(2026, 12, 6, 0, 30), st)
        assert out == {"next_run_at": datetime(2026, 12, 7, 0, 15),
                       "next_retry_at": datetime(2026, 12, 6, 1, 20)}
        assert due_run(datetime(2026, 12, 6, 1, 19), st) is None
        assert due_run(datetime(2026, 12, 6, 1, 20), st) == "retry"

    def test_late_slot_retry_crosses_midnight(self):
        # The 23:30 slot failed at 23:40: the retry falls on the next day,
        # long before that day's slot.
        st = _st(refresh_time="23:30", status="error", failed_attempts=1,
                 started_at=datetime(2026, 12, 6, 23, 30, 20), finished_at=datetime(2026, 12, 6, 23, 40))
        out = next_runs(datetime(2026, 12, 7, 0, 10), st)
        assert out == {"next_run_at": datetime(2026, 12, 7, 23, 30),
                       "next_retry_at": datetime(2026, 12, 7, 0, 40)}
        assert due_run(datetime(2026, 12, 7, 0, 40), st) == "retry"

    def test_retry_after_the_next_midnight_slot_is_dropped(self):
        # Attempt 2 of yesterday's 00:30 cycle failed at 23:50; the retry (00:50) would come after
        # the 00:30 slot, which starts a new cycle instead.
        st = _st(refresh_time="00:30", status="error", failed_attempts=2,
                 started_at=datetime(2026, 12, 6, 23, 45), finished_at=datetime(2026, 12, 6, 23, 50))
        out = next_runs(datetime(2026, 12, 7, 0, 0), st)
        assert out == {"next_run_at": datetime(2026, 12, 7, 0, 30), "next_retry_at": None}
        assert due_run(datetime(2026, 12, 7, 0, 29), st) is None
        assert due_run(datetime(2026, 12, 7, 0, 30), st) == "slot"

    def test_slot_at_midnight_exactly(self):
        st = _st(refresh_time="00:00", started_at=datetime(2026, 12, 5, 0, 0, 20),
                 finished_at=datetime(2026, 12, 5, 0, 5))
        assert due_run(datetime(2026, 12, 5, 23, 59, 59), st) is None
        assert due_run(datetime(2026, 12, 6, 0, 0), st) == "slot"
        assert next_runs(datetime(2026, 12, 6, 0, 0), st)["next_run_at"] == datetime(2026, 12, 6, 0, 0)

    def test_retry_exactly_at_the_slot_lets_the_slot_win(self):
        # retry == next slot: still reported, but due_run starts a new cycle.
        st = _st(refresh_time="12:00", status="error", failed_attempts=1,
                 started_at=datetime(2026, 12, 6, 10, 58), finished_at=datetime(2026, 12, 6, 11, 0))
        # started 10:58 is after yesterday's slot -> next slot today 12:00
        out = next_runs(datetime(2026, 12, 6, 11, 30), st)
        assert out == {"next_run_at": datetime(2026, 12, 6, 12, 0),
                       "next_retry_at": datetime(2026, 12, 6, 12, 0)}
        assert due_run(datetime(2026, 12, 6, 12, 0), st) == "slot"


class TestRefreshTimeChangedInErrorCycle:
    """The 12:00 slot failed at 12:04 (FAILED); at 12:30 the admin moves the
    daily time. The status is recomputed from the new time on every read."""

    NOW = datetime(2026, 12, 6, 12, 30)

    def test_moved_later_today_before_the_retry(self):
        # 13:00 comes before the 13:04 retry: the slot starts a new cycle.
        st = _st(**{**FAILED, "refresh_time": "13:00"})
        assert next_runs(self.NOW, st) == {"next_run_at": datetime(2026, 12, 6, 13, 0),
                                           "next_retry_at": None}
        assert due_run(datetime(2026, 12, 6, 13, 0), st) == "slot"

    def test_moved_later_today_after_the_retry(self):
        st = _st(**{**FAILED, "refresh_time": "18:00"})
        assert next_runs(self.NOW, st) == {"next_run_at": datetime(2026, 12, 6, 18, 0),
                                           "next_retry_at": datetime(2026, 12, 6, 13, 4)}
        assert due_run(datetime(2026, 12, 6, 13, 4), st) == "retry"

    def test_moved_earlier_before_the_failed_run(self):
        # 10:00 was already served (the run started 12:00:30): next slot is
        # tomorrow 10:00, the pending retry stays.
        st = _st(**{**FAILED, "refresh_time": "10:00"})
        assert next_runs(self.NOW, st) == {"next_run_at": datetime(2026, 12, 7, 10, 0),
                                           "next_retry_at": datetime(2026, 12, 6, 13, 4)}
        assert due_run(self.NOW, st) is None

    def test_moved_to_a_passed_time_after_the_failed_run(self):
        # 12:20 passed after the failed run started: that slot is owed and
        # starts now as a new cycle (same rule as switching on late).
        st = _st(**{**FAILED, "refresh_time": "12:20"})
        assert next_runs(self.NOW, st)["next_run_at"] == datetime(2026, 12, 6, 12, 20)
        assert due_run(self.NOW, st) == "slot"

    def test_exhausted_cycle_moved_later_today_runs_today(self):
        st = _st(status="error", failed_attempts=MAX_FAILED_ATTEMPTS, refresh_time="18:00",
                 started_at=datetime(2026, 12, 6, 14, 6, 10), finished_at=datetime(2026, 12, 6, 14, 8))
        assert next_runs(datetime(2026, 12, 6, 15, 0), st) == {
            "next_run_at": datetime(2026, 12, 6, 18, 0), "next_retry_at": None}
        assert due_run(datetime(2026, 12, 6, 18, 0), st) == "slot"
