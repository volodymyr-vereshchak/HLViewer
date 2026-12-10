"""Automatic weather update: settings, the server-side download (Open-Meteo
replaced by an httpx MockTransport), failures, and the scheduler's timing."""
from datetime import date, datetime, timedelta

import httpx
import sqlalchemy as sa

from backend.db.engine import async_session_factory
from backend.db.models import DailyArchive
from backend.hl_engine import scheduler_runner
from backend.services import weather_refresh
from backend.services.weather_refresh import plan_requests
from backend.db.models.weather_model import DateRange

TODAY = date(2026, 11, 8)


async def _archive(line_id: int, days: list[date]) -> None:
    async with async_session_factory() as session:
        for d in days:
            session.add(DailyArchive(line_id=line_id, period=d, volume=1, w_volume_dp=1,
                                     pressure=1, temperature=1, density=0.7))
        await session.commit()


def _fake_open_meteo(calls: list):
    """Answers like the archive API: one location per requested coordinate,
    every day / hour of the requested span."""
    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        calls.append({"host": request.url.host, **dict(q)})
        lats = q["latitude"].split(",")
        if request.url.host.startswith("archive"):
            start, end = date.fromisoformat(q["start_date"]), date.fromisoformat(q["end_date"])
        else:  # forecast: the past week and 16 days ahead
            start = TODAY - timedelta(days=int(q["past_days"]))
            end = TODAY + timedelta(days=int(q["forecast_days"]) - 1)
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        locs = []
        for i, lat in enumerate(lats):
            loc = {"latitude": float(lat), "longitude": 35.0}
            if "daily" in q:
                loc["daily"] = {"time": [d.isoformat() for d in days],
                                "temperature_2m_mean": [float(i)] * len(days)}
            if "hourly" in q:
                times = [f"{d.isoformat()}T{h:02d}:00" for d in days for h in range(24)]
                loc["hourly"] = {"time": times, "temperature_2m": [1.5] * len(times)}
            locs.append(loc)
        return httpx.Response(200, json=locs if len(locs) > 1 else locs[0])
    return httpx.MockTransport(handler)


async def _point(client, branch, name, lines=()):
    resp = await client.post("/weather/points", json={
        "branch_id": branch, "name": name, "latitude": 47.8, "longitude": 35.1,
        "lines": [{"kind": "physical", "id": i} for i in lines],
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestSettings:
    async def test_off_by_default_and_editable(self, admin_client):
        st = (await admin_client.get("/weather/auto")).json()
        assert st["auto_enabled"] is False
        assert st["refresh_time"] == "12:00"
        st = (await admin_client.put("/weather/auto", json={"auto_enabled": True, "refresh_time": "06:30"})).json()
        assert (st["auto_enabled"], st["refresh_time"]) == (True, "06:30")

    async def test_bad_time_is_rejected(self, admin_client):
        assert (await admin_client.put("/weather/auto", json={"refresh_time": "25:00"})).status_code == 422

    async def test_viewer_cannot_touch_it(self, viewer_client):
        assert (await viewer_client.get("/weather/auto")).status_code == 403
        assert (await viewer_client.post("/weather/auto/run")).status_code == 403


class TestRun:
    async def test_fetches_only_the_gaps_and_records_the_result(self, admin_client, seed_topology):
        b, l1 = seed_topology["branch"], seed_topology["line1"]
        span = [TODAY - timedelta(days=d) for d in range(20, 9, -1)]  # 19.10 … 29.10
        await _archive(l1, span)
        p1 = await _point(admin_client, b, "A", [l1])
        p2 = await _point(admin_client, b, "B")
        # Point A already has the first three days.
        await admin_client.post("/weather/import", json={
            "point_id": p1["id"], "daily": [{"day": d.isoformat(), "t_mean": 9} for d in span[:3]],
        })

        calls: list = []
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=_fake_open_meteo(calls))

        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "done", st
        daily_calls = [c for c in calls if "daily" in c and c["host"].startswith("archive")]
        # B lacks the whole span, so the group asks from its start.
        assert [(c["start_date"], c["end_date"]) for c in daily_calls] == [("2026-10-19", "2026-10-29")]
        assert daily_calls[0]["latitude"].count(",") == 1  # both points, one request
        assert daily_calls[0]["timezone"] == "Europe/Kyiv"

        rows = (await admin_client.get("/weather/daily", params={
            "point_id": [p1["id"], p2["id"]], "date_from": "2026-10-19", "date_to": "2026-10-29",
        })).json()
        assert len(rows) == 22
        # Location order is point order: A got 0.0, B got 1.0.
        assert {r["t_mean"] for r in rows if r["point_id"] == p2["id"]} == {1.0}
        plan = (await admin_client.get("/weather/plan", params={"branch_id": b})).json()
        assert all(not m["daily"] and not m["hourly"] for m in plan["points"])
        # 7 past + 16 ahead = 23 forecast days per point, none of them on a
        # day the archive has (19.10–29.10 is older than the past week).
        assert st["result"] == f"{22} / {2 * 11 * 24}; прогноз {2 * 23} / {2 * 23 * 24}"
        fc = [c for c in calls if c["host"] == "api.open-meteo.com"]
        assert len(fc) == 1 and fc[0]["forecast_days"] == "16"
        ahead = (await admin_client.get("/weather/daily", params={
            "point_id": p1["id"], "date_from": TODAY.isoformat(), "date_to": TODAY.isoformat()})).json()
        assert ahead[0]["source"] == "forecast"

    async def test_an_api_refusal_is_reported(self, admin_client, seed_topology):
        await _archive(seed_topology["line1"], [TODAY - timedelta(days=15)])
        await _point(admin_client, seed_topology["branch"], "A")

        def refuse(request):
            return httpx.Response(400, json={"error": True, "reason": "end_date out of range"})
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=httpx.MockTransport(refuse))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "error"
        assert "end_date out of range" in st["error"]

    async def test_no_internet_is_reported(self, admin_client, seed_topology):
        await _archive(seed_topology["line1"], [TODAY - timedelta(days=15)])
        await _point(admin_client, seed_topology["branch"], "A")

        def offline(request):
            raise httpx.ConnectError("no route to host")
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=httpx.MockTransport(offline))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "error"
        assert "ConnectError" in st["error"]

    async def test_a_running_job_cannot_be_started_twice(self, admin_client):
        assert await weather_refresh.acquire(trigger="manual")
        assert (await admin_client.post("/weather/auto/run")).status_code == 409
        assert not await weather_refresh.acquire(trigger="manual")


class TestRetries:
    async def _setup(self, admin_client, seed_topology, monkeypatch):
        await _archive(seed_topology["line1"], [TODAY - timedelta(days=15)])
        await _point(admin_client, seed_topology["branch"], "A")
        waits: list = []

        async def no_wait(sec):
            waits.append(sec)
        monkeypatch.setattr(weather_refresh, "_sleep", no_wait)
        return waits

    async def test_an_overload_is_retried_until_it_passes(self, admin_client, seed_topology, monkeypatch):
        waits = await self._setup(admin_client, seed_topology, monkeypatch)
        calls: list = []
        good = _fake_open_meteo(calls)
        refused = {"n": 0}

        def flaky(request):
            if refused["n"] < 2:
                refused["n"] += 1
                return httpx.Response(429, json={"error": True, "reason": "The service is overloaded"})
            return good.handler(request)
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=httpx.MockTransport(flaky))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "done", st
        assert weather_refresh.RETRY_DELAYS_SEC[0] in waits and weather_refresh.RETRY_DELAYS_SEC[1] in waits

    async def test_a_lasting_overload_ends_in_an_error_after_the_retries(self, admin_client, seed_topology, monkeypatch):
        waits = await self._setup(admin_client, seed_topology, monkeypatch)

        def busy(request):
            return httpx.Response(400, json={"error": True, "reason": "The service is overloaded"})
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=httpx.MockTransport(busy))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "error"
        assert "overloaded" in st["error"] and "5 спроб" in st["error"]
        assert [w for w in waits if w > weather_refresh.REQUEST_PAUSE_SEC] == list(weather_refresh.RETRY_DELAYS_SEC)

    async def test_a_bad_request_is_not_retried(self, admin_client, seed_topology, monkeypatch):
        waits = await self._setup(admin_client, seed_topology, monkeypatch)

        def bad(request):
            return httpx.Response(400, json={"error": True, "reason": "Parameter 'latitude' is out of range"})
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=httpx.MockTransport(bad))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "error" and "out of range" in st["error"]
        assert [w for w in waits if w > weather_refresh.REQUEST_PAUSE_SEC] == []


SLOT = {"trigger": "auto", "new_cycle": True}
RETRY = {"trigger": "auto", "new_cycle": False}


async def _job(**cols):
    sets = ", ".join(f"{k} = :{k}" for k in cols)
    async with async_session_factory() as session:
        await session.execute(sa.text(f"UPDATE weather_job SET {sets} WHERE id = 1"), cols)
        await session.commit()


class TestSchedule:
    async def _armed(self, admin_client, monkeypatch, time="12:00"):
        await admin_client.put("/weather/auto", json={"auto_enabled": True, "refresh_time": time})
        started = []

        async def fake_start(**kwargs):
            started.append(kwargs)
            return True
        monkeypatch.setattr(weather_refresh, "start_in_background", fake_start)
        return started

    async def test_off_means_never(self, admin_client, monkeypatch):
        started = await self._armed(admin_client, monkeypatch)
        await admin_client.put("/weather/auto", json={"auto_enabled": False})
        await scheduler_runner.maybe_refresh_weather()
        assert started == []

    async def test_a_passed_slot_runs_once(self, admin_client, monkeypatch):
        slot = (datetime.now() - timedelta(minutes=5)).strftime("%H:%M")
        started = await self._armed(admin_client, monkeypatch, slot)
        await scheduler_runner.maybe_refresh_weather()
        assert started == [SLOT]
        # The run has started since the slot: nothing more is due today.
        assert await weather_refresh.acquire(**SLOT)
        await scheduler_runner.maybe_refresh_weather()
        assert started == [SLOT]

    async def _failed(self, admin_client, monkeypatch, ago: timedelta, trigger="auto", failed=1):
        """Armed with today's slot already served by a run that failed `ago`
        before now (`ago` well under 3 h), so only the retry rule can start
        anything. The slot is ~3 h back, across midnight too."""
        now = datetime.now()
        started = await self._armed(admin_client, monkeypatch, (now - timedelta(hours=3)).strftime("%H:%M"))
        await _job(status="error", error="boom", started_at=now - ago - timedelta(minutes=1),
                   finished_at=now - ago, trigger=trigger, failed_attempts=failed)
        return started

    async def test_a_scheduled_failure_is_retried_after_an_hour(self, admin_client, monkeypatch):
        started = await self._failed(admin_client, monkeypatch, timedelta(minutes=61))
        st = (await admin_client.get("/weather/auto")).json()
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("error", "auto", 1)
        assert datetime.fromisoformat(st["next_retry_at"]) <= datetime.now()
        await scheduler_runner.maybe_refresh_weather()
        assert started == [RETRY]

    async def test_not_retried_before_the_hour(self, admin_client, monkeypatch):
        started = await self._failed(admin_client, monkeypatch, timedelta(minutes=10))
        st = (await admin_client.get("/weather/auto")).json()
        retry = datetime.fromisoformat(st["next_retry_at"])
        assert datetime.now() < retry <= datetime.fromisoformat(st["next_run_at"])
        await scheduler_runner.maybe_refresh_weather()
        assert started == []

    async def test_no_retry_when_off(self, admin_client, monkeypatch):
        started = await self._failed(admin_client, monkeypatch, timedelta(minutes=61))
        await admin_client.put("/weather/auto", json={"auto_enabled": False})
        st = (await admin_client.get("/weather/auto")).json()
        assert st["next_retry_at"] is None and st["next_run_at"] is None
        await scheduler_runner.maybe_refresh_weather()
        assert started == []

    async def test_a_manual_failure_is_not_retried(self, admin_client, monkeypatch):
        started = await self._failed(admin_client, monkeypatch, timedelta(minutes=61),
                                     trigger="manual", failed=0)
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "error" and st["next_retry_at"] is None
        await scheduler_runner.maybe_refresh_weather()
        assert started == []

    async def test_the_third_failure_waits_for_the_next_slot(self, admin_client, monkeypatch):
        started = await self._failed(admin_client, monkeypatch, timedelta(minutes=61),
                                     failed=weather_refresh.MAX_FAILED_ATTEMPTS)
        st = (await admin_client.get("/weather/auto")).json()
        assert st["failed_attempts"] == 3 and st["next_retry_at"] is None
        assert datetime.fromisoformat(st["next_run_at"]) > datetime.now()
        await scheduler_runner.maybe_refresh_weather()
        assert started == []

    async def test_the_next_slot_starts_a_fresh_cycle(self, admin_client, monkeypatch):
        now = datetime.now()
        started = await self._armed(admin_client, monkeypatch, (now - timedelta(minutes=5)).strftime("%H:%M"))
        # Yesterday's cycle used up its attempts.
        await _job(status="error", error="boom", trigger="auto", failed_attempts=3,
                   started_at=now - timedelta(hours=23), finished_at=now - timedelta(hours=22))
        await scheduler_runner.maybe_refresh_weather()
        assert started == [SLOT]
        assert await weather_refresh.acquire(**SLOT)
        st = (await admin_client.get("/weather/auto")).json()
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("running", "auto", 0)

    async def test_a_dead_scheduled_run_counts_and_is_retried(self, admin_client, monkeypatch):
        now = datetime.now()
        started = await self._armed(admin_client, monkeypatch, (now - timedelta(hours=3)).strftime("%H:%M"))
        assert await weather_refresh.acquire(**SLOT)
        # Silent past the stale limit and started over an hour ago.
        async with async_session_factory() as session:
            await session.execute(sa.text(
                "UPDATE weather_job SET started_at = :s, "
                "updated_at = now() - make_interval(secs => :stale + 60) WHERE id = 1"
            ), {"s": now - timedelta(minutes=70), "stale": weather_refresh.STALE_SECONDS})
            await session.commit()
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "error" and st["finished_at"] is None
        assert st["failed_attempts"] == 1 and st["next_retry_at"] is not None
        await scheduler_runner.maybe_refresh_weather()
        assert started == [RETRY]
        # The retry taking the lock over stores the dead attempt.
        assert await weather_refresh.acquire(**RETRY)
        st = (await admin_client.get("/weather/auto")).json()
        assert (st["status"], st["failed_attempts"]) == ("running", 1)


class TestFinalizeIdentity:
    async def test_a_woken_run_does_not_overwrite_its_successor(self, admin_client):
        """A run that hung past STALE_SECONDS lost its lock; when it wakes up
        and finalizes, the run that took over stays untouched."""
        old = await weather_refresh.acquire(**SLOT)
        assert old is not None
        await _job(failed_attempts=1)  # say the cycle already had a failure
        async with async_session_factory() as session:
            await session.execute(sa.text(
                "UPDATE weather_job SET updated_at = now() - make_interval(secs => :s) WHERE id = 1"
            ), {"s": weather_refresh.STALE_SECONDS + 60})
            await session.commit()
        new = await weather_refresh.acquire(**RETRY)
        assert new is not None and new != old
        st = await weather_refresh.read_status()
        assert (st["status"], st["failed_attempts"]) == ("running", 2)  # the dead one counted

        await weather_refresh._finalize("error", "late", None, old)
        st = await weather_refresh.read_status()
        assert (st["status"], st["error"], st["failed_attempts"]) == ("running", None, 2)
        assert st["started_at"] == new

        await weather_refresh._finalize("done", None, "ok", new)
        st = await weather_refresh.read_status()
        assert (st["status"], st["result"], st["failed_attempts"]) == ("done", "ok", 0)

    async def test_execute_locked_without_identity_finalizes_its_own_run(self, admin_client):
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=_fake_open_meteo([]))
        st = await weather_refresh.read_status()
        assert st["status"] == "done", st


class TestAttemptCounter:
    """The counter as the real runs move it (Open-Meteo mocked)."""

    async def _run(self, transport, **trigger):
        assert await weather_refresh.acquire(**trigger)
        await weather_refresh.execute_locked(today=TODAY, transport=transport)
        return await weather_refresh.read_status()

    async def test_auto_failures_count_manual_failures_do_not_successes_reset(
            self, admin_client, seed_topology, monkeypatch):
        await _archive(seed_topology["line1"], [TODAY - timedelta(days=15)])
        await _point(admin_client, seed_topology["branch"], "A")

        async def no_wait(sec):
            pass
        monkeypatch.setattr(weather_refresh, "_sleep", no_wait)

        def offline(request):
            raise httpx.ConnectError("no route to host")
        down = httpx.MockTransport(offline)
        up = _fake_open_meteo([])

        st = await self._run(down, **SLOT)
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("error", "auto", 1)
        st = await self._run(down, **RETRY)
        assert st["failed_attempts"] == 2
        st = await self._run(down, trigger="manual")
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("error", "manual", 2)
        st = await self._run(up, trigger="manual")  # a manual success cancels the retry
        assert (st["status"], st["failed_attempts"], st["next_retry_at"]) == ("done", 0, None)
        st = await self._run(down, **RETRY)
        assert st["failed_attempts"] == 1
        st = await self._run(up, **RETRY)
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("done", "auto", 0)
        st = await self._run(down, **RETRY)
        st = await self._run(down, **SLOT)  # a new slot starts over
        assert st["failed_attempts"] == 1


def test_plan_requests_groups_by_ten_and_cuts_by_year():
    r = DateRange
    gaps = [{"daily": [], "hourly": []} for _ in range(12)]
    gaps[11]["daily"] = [r(first=date(2025, 12, 1), last=date(2026, 1, 10))]
    reqs = plan_requests(gaps, date(2026, 1, 5))
    # Only the point with the gap is asked for.
    assert reqs == [
        {"kind": "daily", "indexes": [11], "start": date(2025, 12, 1), "end": date(2025, 12, 31)},
        {"kind": "daily", "indexes": [11], "start": date(2026, 1, 1), "end": date(2026, 1, 5)},
    ]


def test_one_old_gap_is_its_own_small_request():
    r = DateRange
    gaps = [{"daily": [], "hourly": []} for _ in range(3)]
    gaps[0]["daily"] = [r(first=date(2025, 3, 10), last=date(2025, 3, 10))]
    gaps[1]["daily"] = [r(first=date(2026, 10, 30), last=date(2026, 11, 1))]
    gaps[2]["daily"] = [r(first=date(2026, 10, 31), last=date(2026, 11, 1))]
    reqs = plan_requests(gaps, date(2026, 11, 1))
    assert reqs == [
        {"kind": "daily", "indexes": [0], "start": date(2025, 3, 10), "end": date(2025, 3, 10)},
        {"kind": "daily", "indexes": [1, 2], "start": date(2026, 10, 30), "end": date(2026, 11, 1)},
    ]


STATUS_KEYS = {"auto_enabled", "refresh_time", "status", "started_at", "finished_at", "error",
               "result", "trigger", "failed_attempts", "next_run_at", "next_retry_at"}


class TestStatusFieldsOverHttp:
    """GET / PUT /weather/auto and POST /weather/auto/run all return the
    trigger, the attempt counter and the computed next run / retry."""

    async def test_get_and_put_return_the_schedule_fields(self, admin_client):
        st = (await admin_client.get("/weather/auto")).json()
        assert STATUS_KEYS <= set(st)
        assert (st["trigger"], st["failed_attempts"], st["next_run_at"], st["next_retry_at"]) == \
            ("auto", 0, None, None)

        resp = await admin_client.put("/weather/auto", json={"auto_enabled": True, "refresh_time": "03:15"})
        assert resp.status_code == 200
        st = resp.json()
        assert STATUS_KEYS <= set(st)
        nxt = datetime.fromisoformat(st["next_run_at"])
        # Never run: the last 03:15 is owed (at or before now, within a day).
        assert (nxt.hour, nxt.minute) == (3, 15)
        assert datetime.now() - timedelta(days=1) < nxt <= datetime.now()
        assert st["next_retry_at"] is None

        st = (await admin_client.put("/weather/auto", json={"auto_enabled": False})).json()
        assert st["next_run_at"] is None and st["next_retry_at"] is None

    async def test_put_reports_a_pending_retry(self, admin_client):
        await admin_client.get("/weather/auto")  # creates the weather_job row
        now = datetime.now()
        await _job(status="error", error="boom", trigger="auto", failed_attempts=1,
                   started_at=now - timedelta(minutes=11), finished_at=now - timedelta(minutes=10))
        # Slot ~3 h back (already served by the failed run).
        st = (await admin_client.put("/weather/auto", json={
            "auto_enabled": True, "refresh_time": (now - timedelta(hours=3)).strftime("%H:%M")})).json()
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("error", "auto", 1)
        retry = datetime.fromisoformat(st["next_retry_at"])
        assert abs(retry - (now + timedelta(minutes=50))) < timedelta(seconds=5)
        assert datetime.fromisoformat(st["next_run_at"]) > retry

    async def test_run_now_is_manual_and_keeps_the_counter(self, admin_client, monkeypatch):
        ran = []

        async def fake_execute(**kwargs):  # no network: the run itself is skipped
            ran.append(kwargs)
        monkeypatch.setattr(weather_refresh, "execute_locked", fake_execute)
        now = datetime.now()
        await admin_client.put("/weather/auto", json={
            "auto_enabled": True, "refresh_time": (now - timedelta(hours=3)).strftime("%H:%M")})
        await _job(status="error", error="boom", trigger="auto", failed_attempts=2,
                   started_at=now - timedelta(minutes=11), finished_at=now - timedelta(minutes=10))

        resp = await admin_client.post("/weather/auto/run")
        assert resp.status_code == 202, resp.text
        st = resp.json()
        assert STATUS_KEYS <= set(st)
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("running", "manual", 2)
        assert st["next_retry_at"] is None  # nothing is retried while running
        assert st["next_run_at"] is not None
        # The detached task got to run (and did nothing), knowing its identity.
        for task in list(weather_refresh._background):
            await task
        assert ran == [{"started": datetime.fromisoformat(st["started_at"])}]

    async def test_manual_success_over_http_cancels_the_pending_retry(self, admin_client, monkeypatch):
        """A manual run that succeeds between scheduled attempts resets the
        counter, so the pending scheduled retry is dropped."""
        async def fake_execute(**kwargs):
            await weather_refresh._finalize("done", None, "0 / 0; прогноз 0 / 0", kwargs["started"])
        monkeypatch.setattr(weather_refresh, "execute_locked", fake_execute)
        now = datetime.now()
        await admin_client.put("/weather/auto", json={
            "auto_enabled": True, "refresh_time": (now - timedelta(hours=3)).strftime("%H:%M")})
        await _job(status="error", error="boom", trigger="auto", failed_attempts=1,
                   started_at=now - timedelta(minutes=11), finished_at=now - timedelta(minutes=10))

        assert (await admin_client.post("/weather/auto/run")).status_code == 202
        for task in list(weather_refresh._background):
            await task
        st = (await admin_client.get("/weather/auto")).json()
        assert (st["status"], st["trigger"], st["failed_attempts"]) == ("done", "manual", 0)
        assert st["next_retry_at"] is None
        assert datetime.fromisoformat(st["next_run_at"]) > datetime.now()

    async def test_refresh_time_moved_in_an_error_cycle(self, admin_client, monkeypatch):
        """Moving the daily time while a retry is pending: a slot coming
        before the retry replaces it; a slot already passed since the failed
        run is owed at once and the scheduler starts a new cycle."""
        started = []

        async def fake_start(**kwargs):
            started.append(kwargs)
            return True
        monkeypatch.setattr(weather_refresh, "start_in_background", fake_start)
        now = datetime.now().replace(second=0, microsecond=0)
        await admin_client.put("/weather/auto", json={
            "auto_enabled": True, "refresh_time": (now - timedelta(hours=3)).strftime("%H:%M")})
        await _job(status="error", error="boom", trigger="auto", failed_attempts=1,
                   started_at=now - timedelta(minutes=21), finished_at=now - timedelta(minutes=20))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["next_retry_at"] is not None

        # Slot 30 min ahead, before the retry (40 min ahead): retry dropped.
        st = (await admin_client.put("/weather/auto", json={
            "refresh_time": (now + timedelta(minutes=30)).strftime("%H:%M")})).json()
        assert st["next_retry_at"] is None
        assert datetime.fromisoformat(st["next_run_at"]) == now + timedelta(minutes=30)
        await scheduler_runner.maybe_refresh_weather()
        assert started == []

        # Slot 10 min back, after the failed run started: owed, new cycle.
        st = (await admin_client.put("/weather/auto", json={
            "refresh_time": (now - timedelta(minutes=10)).strftime("%H:%M")})).json()
        assert datetime.fromisoformat(st["next_run_at"]) == now - timedelta(minutes=10)
        await scheduler_runner.maybe_refresh_weather()
        assert started == [SLOT]


class TestArchiveLagInRefresh:
    async def test_the_lag_constant_is_shared_with_the_dao(self):
        """weather_refresh imports ARCHIVE_LAG_DAYS from weather_dao and never
        assigns its own copy that could drift from the DAO's."""
        import ast
        import inspect
        from backend.db.dao import weather_dao
        tree = ast.parse(inspect.getsource(weather_refresh))
        assigned = {
            t.id
            for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(t, ast.Name)
        }
        assert "ARCHIVE_LAG_DAYS" not in assigned
        imported = {
            a.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "backend.db.dao.weather_dao"
            for a in node.names
        }
        assert "ARCHIVE_LAG_DAYS" in imported
        assert weather_dao.ARCHIVE_LAG_DAYS == 7

    async def test_refetches_preliminary_days_and_stops_the_lag_before_today(
            self, admin_client, seed_topology):
        """Hostlib reaches yesterday; the point has final archive days up to
        TODAY-10 and preliminary ones (written a day after) for TODAY-9..-8.
        The run asks the archive for TODAY-9..TODAY-7 only (never past the
        lag), and afterwards those days are closed."""
        from backend.db.dao.weather_dao import WeatherDao
        b, l1 = seed_topology["branch"], seed_topology["line1"]
        span = [TODAY - timedelta(days=d) for d in range(12, 0, -1)]  # TODAY-12 .. TODAY-1
        await _archive(l1, span)
        p = await _point(admin_client, b, "A", [l1])
        stored = [d for d in span if d <= TODAY - timedelta(days=8)]
        resp = await admin_client.post("/weather/import", json={
            "point_id": p["id"], "daily": [{"day": d.isoformat(), "t_mean": 9} for d in stored]})
        assert resp.status_code < 300, resp.text
        async with async_session_factory() as session:
            await session.execute(sa.text(
                "UPDATE weather_daily SET updated_at = day + interval '1 day' "
                "WHERE point_id = :p AND day >= :d"), {"p": p["id"], "d": TODAY - timedelta(days=9)})
            await session.commit()

        calls: list = []
        assert await weather_refresh.acquire(trigger="manual")
        await weather_refresh.execute_locked(today=TODAY, transport=_fake_open_meteo(calls))
        st = (await admin_client.get("/weather/auto")).json()
        assert st["status"] == "done", st

        archive = [c for c in calls if c["host"].startswith("archive")]
        daily = [(c["start_date"], c["end_date"]) for c in archive if "daily" in c]
        hourly = [(c["start_date"], c["end_date"]) for c in archive if "hourly" in c]
        lag_end = (TODAY - timedelta(days=weather_refresh.ARCHIVE_LAG_DAYS)).isoformat()
        assert daily == [((TODAY - timedelta(days=9)).isoformat(), lag_end)]
        assert hourly == [((TODAY - timedelta(days=12)).isoformat(), lag_end)]
        assert all(c["end_date"] <= lag_end for c in archive)

        # The refetch moved updated_at past the lag: TODAY-12..TODAY-7 closed.
        async with async_session_factory() as session:
            [m] = await WeatherDao(session).missing(
                [p["id"]], TODAY - timedelta(days=12), TODAY - timedelta(days=7))
        assert (m.daily, m.hourly) == ([], [])
