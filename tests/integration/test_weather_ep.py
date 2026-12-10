"""Analytics weather: points and their lines, import (upsert, nulls, DST
duplicates), the download plan, reads and branch scoping."""
from datetime import date, datetime, timedelta

from backend.db.engine import async_session_factory
from backend.db.models import DailyArchive


async def _point(client, branch_id, name="ГРС Тест", lines=(), lat=47.84, lon=35.17):
    resp = await client.post("/weather/points", json={
        "branch_id": branch_id, "name": name, "latitude": lat, "longitude": lon,
        "lines": [{"kind": "physical", "id": i} for i in lines],
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _archive(line_id: int, days: list[date]) -> None:
    async with async_session_factory() as session:
        for d in days:
            session.add(DailyArchive(
                line_id=line_id, period=d, volume=1, w_volume_dp=1,
                pressure=1, temperature=1, density=0.7,
            ))
        await session.commit()


class TestPoints:
    async def test_create_lists_lines_and_empty_coverage(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"], lines=[seed_topology["line1"]])
        assert p["lines"] == [{"kind": "physical", "id": seed_topology["line1"]}]
        assert p["daily"] == {"first": None, "last": None, "count": 0}

        listed = (await admin_client.get(
            "/weather/points", params={"branch_id": seed_topology["branch"]})).json()
        assert [x["id"] for x in listed] == [p["id"]]

    async def test_duplicate_name_in_branch_is_409(self, admin_client, seed_topology):
        await _point(admin_client, seed_topology["branch"])
        resp = await admin_client.post("/weather/points", json={
            "branch_id": seed_topology["branch"], "name": "ГРС Тест",
            "latitude": 1, "longitude": 1,
        })
        assert resp.status_code == 409

    async def test_a_line_moves_to_the_point_that_takes_it(self, admin_client, seed_topology):
        b, l1 = seed_topology["branch"], seed_topology["line1"]
        a = await _point(admin_client, b, "A", lines=[l1])
        c = await _point(admin_client, b, "B", lines=[l1])
        listed = {x["id"]: x for x in (await admin_client.get(
            "/weather/points", params={"branch_id": b})).json()}
        assert listed[a["id"]]["lines"] == []
        assert listed[c["id"]]["lines"] == [{"kind": "physical", "id": l1}]

    async def test_patch_replaces_lines_only_when_given(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"], lines=[seed_topology["line1"]])
        moved = (await admin_client.patch(
            f"/weather/points/{p['id']}", json={"latitude": 48.0})).json()
        assert moved["latitude"] == 48.0
        assert len(moved["lines"]) == 1
        cleared = (await admin_client.patch(
            f"/weather/points/{p['id']}", json={"lines": []})).json()
        assert cleared["lines"] == []

    async def test_unknown_line_kind_is_rejected(self, admin_client, seed_topology):
        resp = await admin_client.post("/weather/points", json={
            "branch_id": seed_topology["branch"], "name": "X", "latitude": 1, "longitude": 1,
            "lines": [{"kind": "bogus", "id": 1}],
        })
        assert resp.status_code == 422

    async def test_viewer_cannot_write(self, viewer_client, seed_topology):
        resp = await viewer_client.post("/weather/points", json={
            "branch_id": seed_topology["branch"], "name": "X", "latitude": 1, "longitude": 1,
        })
        assert resp.status_code == 403

    async def test_delete_takes_the_rows_with_it(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await admin_client.post("/weather/import", json={
            "point_id": p["id"], "daily": [{"day": "2026-01-01", "t_mean": -3}],
        })
        assert (await admin_client.delete(f"/weather/points/{p['id']}")).status_code == 204
        assert (await admin_client.get("/weather/points")).json() == []


class TestImport:
    async def test_upsert_overwrites_and_drops_empty_rows(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        first = (await admin_client.post("/weather/import", json={
            "point_id": p["id"],
            "daily": [
                {"day": "2026-01-01", "t_mean": -3, "t_min": -6, "t_max": 0},
                # Yesterday, all nulls: the reanalysis has not reached it yet.
                {"day": (date.today() - timedelta(days=1)).isoformat()},
            ],
        })).json()
        assert first == {"daily": 1, "hourly": 0}
        await admin_client.post("/weather/import", json={
            "point_id": p["id"], "daily": [{"day": "2026-01-01", "t_mean": -4}],
        })
        rows = (await admin_client.get("/weather/daily", params={
            "point_id": p["id"], "date_from": "2026-01-01", "date_to": date.today().isoformat(),
        })).json()
        assert len(rows) == 1
        assert rows[0]["t_mean"] == -4
        assert rows[0]["source"] == "archive"
        assert rows[0]["t_min"] is None  # the second import said nothing about it

    async def test_a_repeated_hour_keeps_the_last(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        res = (await admin_client.post("/weather/import", json={
            "point_id": p["id"],
            "hourly": [
                {"stamp": "2026-10-25T03:00:00", "temperature": 5},
                {"stamp": "2026-10-25T03:00:00", "temperature": 4},
            ],
        })).json()
        assert res["hourly"] == 1
        rows = (await admin_client.get("/weather/hourly", params={
            "point_id": p["id"], "date_from": "2026-10-25", "date_to": "2026-10-25",
        })).json()
        assert [r["temperature"] for r in rows] == [4]

    async def test_coverage_shows_in_the_point(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await admin_client.post("/weather/import", json={
            "point_id": p["id"],
            "daily": [{"day": "2026-01-01", "t_mean": 1}, {"day": "2026-01-05", "t_mean": 2}],
            "hourly": [{"stamp": "2026-01-03T10:00:00", "temperature": 1}],
        })
        got = (await admin_client.get("/weather/points")).json()[0]
        assert got["daily"] == {"first": "2026-01-01", "last": "2026-01-05", "count": 2}
        assert got["hourly"] == {"first": "2026-01-03", "last": "2026-01-03", "count": 1}


class TestPlan:
    async def test_archive_span_and_missing_runs(self, admin_client, seed_topology):
        b = seed_topology["branch"]
        await _archive(seed_topology["line1"], [date(2026, 1, 1), date(2026, 1, 10)])
        p = await _point(admin_client, b)
        hours = [
            {"stamp": (datetime(2026, 1, 2) + timedelta(hours=h)).isoformat(), "temperature": 0}
            for h in range(24)
        ]
        await admin_client.post("/weather/import", json={
            "point_id": p["id"],
            "daily": [{"day": f"2026-01-0{d}", "t_mean": 0} for d in (3, 4, 5)],
            "hourly": hours,
        })
        plan = (await admin_client.get("/weather/plan", params={"branch_id": b})).json()
        assert plan["archive_first"] == "2026-01-01"
        assert plan["archive_last"] == "2026-01-10"
        [miss] = plan["points"]
        assert miss["daily"] == [
            {"first": "2026-01-01", "last": "2026-01-02"},
            {"first": "2026-01-06", "last": "2026-01-10"},
        ]
        assert miss["hourly"] == [
            {"first": "2026-01-01", "last": "2026-01-01"},
            {"first": "2026-01-03", "last": "2026-01-10"},
        ]

    async def test_a_day_with_23_hours_counts_as_covered(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        hours = [
            {"stamp": (datetime(2026, 3, 29) + timedelta(hours=h)).isoformat(), "temperature": 0}
            for h in range(23)
        ]
        await admin_client.post("/weather/import", json={"point_id": p["id"], "hourly": hours})
        plan = (await admin_client.get("/weather/plan", params={
            "branch_id": seed_topology["branch"],
            "date_from": "2026-03-29", "date_to": "2026-03-29",
        })).json()
        assert plan["points"][0]["hourly"] == []

    async def test_plan_never_asks_for_today(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        today = date.today()
        plan = (await admin_client.get("/weather/plan", params={
            "branch_id": seed_topology["branch"],
            "date_from": (today - timedelta(days=2)).isoformat(),
            "date_to": today.isoformat(),
        })).json()
        [miss] = plan["points"]
        assert miss["point_id"] == p["id"]
        assert miss["daily"][-1]["last"] == (today - timedelta(days=1)).isoformat()


class TestScope:
    async def test_viewer_sees_only_own_branch(
        self, admin_client, scoped_viewer_client, seed_two_branches,
    ):
        mine = await _point(admin_client, seed_two_branches["branch1"], "Своя")
        other = await _point(admin_client, seed_two_branches["branch2"], "Чужа")
        for p in (mine, other):
            await admin_client.post("/weather/import", json={
                "point_id": p["id"], "daily": [{"day": "2026-01-01", "t_mean": 1}],
            })
        listed = (await scoped_viewer_client.get("/weather/points")).json()
        assert [x["id"] for x in listed] == [mine["id"]]
        rows = (await scoped_viewer_client.get("/weather/daily", params={
            "point_id": [mine["id"], other["id"]],
            "date_from": "2026-01-01", "date_to": "2026-01-01",
        })).json()
        assert [r["point_id"] for r in rows] == [mine["id"]]
        plan = await scoped_viewer_client.get(
            "/weather/plan", params={"branch_id": seed_two_branches["branch2"]})
        assert plan.status_code == 404

    async def test_read_span_is_capped(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        resp = await admin_client.get("/weather/daily", params={
            "point_id": p["id"], "date_from": "2020-01-01", "date_to": "2026-01-01",
        })
        assert resp.status_code == 422


class TestLargeImport:
    async def test_a_year_of_hours_in_one_call(self, admin_client, seed_topology):
        """The server imports a whole year per request: 8760 hourly rows bind
        70080 parameters, more than asyncpg's 32767 for one statement."""
        from backend.db.dao.weather_dao import WeatherDao
        from backend.db.models.weather_model import WeatherHourlyRow

        p = await _point(admin_client, seed_topology["branch"])
        rows = [
            WeatherHourlyRow(stamp=datetime(2025, 1, 1) + timedelta(hours=h), temperature=1.0)
            for h in range(8760)
        ]
        async with async_session_factory() as session:
            nd, nh = await WeatherDao(session).import_rows(p["id"], [], rows)
            await session.commit()
        assert (nd, nh) == (0, 8760)
        got = (await admin_client.get("/weather/points")).json()[0]["hourly"]
        assert got == {"first": "2025-01-01", "last": "2025-12-31", "count": 8760}


class TestSources:
    """History overwrites anything; a forecast only a forecast."""

    async def _imp(self, client, pid, source, day, t):
        return (await client.post("/weather/import", json={
            "point_id": pid, "source": source, "daily": [{"day": day, "t_mean": t}],
        })).json()

    async def _row(self, client, pid, day):
        rows = (await client.get("/weather/daily", params={
            "point_id": pid, "date_from": day, "date_to": day})).json()
        return rows[0] if rows else None

    async def test_forecast_never_overwrites_history(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await self._imp(admin_client, p["id"], "archive", "2026-11-01", 5)
        res = await self._imp(admin_client, p["id"], "forecast", "2026-11-01", 9)
        assert res["daily"] == 0
        row = await self._row(admin_client, p["id"], "2026-11-01")
        assert (row["source"], row["t_mean"]) == ("archive", 5)

    async def test_history_replaces_forecast_and_fresh_forecast_replaces_old(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await self._imp(admin_client, p["id"], "forecast", "2026-11-20", 1)
        await self._imp(admin_client, p["id"], "forecast", "2026-11-20", 2)
        row = await self._row(admin_client, p["id"], "2026-11-20")
        assert (row["source"], row["t_mean"]) == ("forecast", 2)
        await self._imp(admin_client, p["id"], "archive", "2026-11-20", 3)
        row = await self._row(admin_client, p["id"], "2026-11-20")
        assert (row["source"], row["t_mean"]) == ("archive", 3)

    async def test_unknown_source_is_rejected(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        resp = await admin_client.post("/weather/import", json={"point_id": p["id"], "source": "guess"})
        assert resp.status_code == 422

    async def test_a_forecast_does_not_count_as_covered(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await self._imp(admin_client, p["id"], "forecast", "2026-01-05", 1)
        plan = (await admin_client.get("/weather/plan", params={
            "branch_id": seed_topology["branch"], "date_from": "2026-01-05", "date_to": "2026-01-05"})).json()
        assert plan["points"][0]["daily"] == [{"first": "2026-01-05", "last": "2026-01-05"}]
        got = (await admin_client.get("/weather/points")).json()[0]
        assert got["daily"]["count"] == 0
        assert got["forecast_until"] == "2026-01-05"

    async def test_an_old_empty_archive_day_stops_being_missing(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await admin_client.post("/weather/import", json={"point_id": p["id"], "daily": [{"day": "2026-01-05"}]})
        plan = (await admin_client.get("/weather/plan", params={
            "branch_id": seed_topology["branch"], "date_from": "2026-01-05", "date_to": "2026-01-05"})).json()
        assert plan["points"][0]["daily"] == []

    async def test_an_empty_answer_never_blanks_stored_values(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await self._imp(admin_client, p["id"], "archive", "2026-01-05", 7)
        await admin_client.post("/weather/import", json={"point_id": p["id"], "daily": [{"day": "2026-01-05"}]})
        row = await self._row(admin_client, p["id"], "2026-01-05")
        assert row["t_mean"] == 7


class TestArchiveLag:
    """An archive row written within ARCHIVE_LAG_DAYS of its day holds
    Open-Meteo's preliminary values and does not close the day."""

    DAY = date(2026, 1, 5)

    async def _import(self, pid, *, daily=(), hourly=(), source="archive"):
        from backend.db.dao.weather_dao import WeatherDao
        async with async_session_factory() as session:
            await WeatherDao(session).import_rows(pid, list(daily), list(hourly), source=source)
            await session.commit()

    async def _written_after(self, pid, days: int) -> None:
        """Pretend every row of the point was written `days` after its day."""
        import sqlalchemy as sa
        async with async_session_factory() as session:
            await session.execute(sa.text(
                "UPDATE weather_daily SET updated_at = day + make_interval(days => :n) + time '12:00' "
                "WHERE point_id = :p"), {"n": days, "p": pid})
            await session.execute(sa.text(
                "UPDATE weather_hourly SET updated_at = stamp::date + make_interval(days => :n) + time '12:00' "
                "WHERE point_id = :p"), {"n": days, "p": pid})
            await session.commit()

    async def _missing(self, pid):
        from backend.db.dao.weather_dao import WeatherDao
        async with async_session_factory() as session:
            [m] = await WeatherDao(session).missing([pid], self.DAY, self.DAY)
        return m

    def _hours(self, value=1.0):
        from backend.db.models.weather_model import WeatherHourlyRow
        return [WeatherHourlyRow(stamp=datetime.combine(self.DAY, datetime.min.time()) + timedelta(hours=h),
                                 temperature=value) for h in range(24)]

    def _day(self, value=1.0):
        from backend.db.models.weather_model import WeatherDailyRow
        return [WeatherDailyRow(day=self.DAY, t_mean=value)]

    async def test_archive_written_a_day_later_is_still_missing(self, admin_client, seed_topology):
        from backend.db.models.weather_model import DateRange
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(), hourly=self._hours())
        await self._written_after(p["id"], 1)
        m = await self._missing(p["id"])
        assert m.daily == [DateRange(first=self.DAY, last=self.DAY)]
        assert m.hourly == [DateRange(first=self.DAY, last=self.DAY)]

    async def test_archive_written_after_the_lag_closes_the_day(self, admin_client, seed_topology):
        from backend.db.dao.weather_dao import ARCHIVE_LAG_DAYS
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(), hourly=self._hours())
        await self._written_after(p["id"], ARCHIVE_LAG_DAYS)
        m = await self._missing(p["id"])
        assert (m.daily, m.hourly) == ([], [])

    async def test_a_refetch_after_the_lag_closes_a_preliminary_day(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(1.0), hourly=self._hours(1.0))
        await self._written_after(p["id"], 1)
        await self._import(p["id"], daily=self._day(2.0), hourly=self._hours(2.0))  # now: > lag
        m = await self._missing(p["id"])
        assert (m.daily, m.hourly) == ([], [])

    async def test_an_empty_marker_for_an_old_day_closes_it(self, admin_client, seed_topology):
        from backend.db.models.weather_model import WeatherDailyRow, WeatherHourlyRow
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(
            p["id"], daily=[WeatherDailyRow(day=self.DAY)],
            hourly=[WeatherHourlyRow(stamp=h.stamp) for h in self._hours()],
        )
        m = await self._missing(p["id"])
        assert (m.daily, m.hourly) == ([], [])

    async def test_an_empty_answer_finalizes_a_preliminary_day_keeping_its_values(
            self, admin_client, seed_topology):
        """Preliminary values, then the archive answers empty past
        ARCHIVE_FINAL_DAYS: the values stay, the day stops being missing
        (otherwise it would be re-requested on every run)."""
        from backend.db.models.weather_model import WeatherDailyRow, WeatherHourlyRow
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(3.0), hourly=self._hours(3.0))
        await self._written_after(p["id"], 1)
        assert (await self._missing(p["id"])).daily
        await self._import(
            p["id"], daily=[WeatherDailyRow(day=self.DAY)],
            hourly=[WeatherHourlyRow(stamp=h.stamp) for h in self._hours()],
        )
        m = await self._missing(p["id"])
        assert (m.daily, m.hourly) == ([], [])
        row = await TestSources()._row(admin_client, p["id"], self.DAY.isoformat())
        assert (row["source"], row["t_mean"]) == ("archive", 3.0)

    async def test_a_forecast_written_late_does_not_close_the_day(self, admin_client, seed_topology):
        from backend.db.dao.weather_dao import ARCHIVE_LAG_DAYS
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(), hourly=self._hours(), source="forecast")
        await self._written_after(p["id"], ARCHIVE_LAG_DAYS + 30)
        m = await self._missing(p["id"])
        assert m.daily and m.hourly

    async def test_an_empty_answer_finalizes_an_old_forecast_keeping_its_values(
            self, admin_client, seed_topology):
        """A forecast with values for a day older than ARCHIVE_FINAL_DAYS
        (e.g. relabeled by migration b8d2f4a6c0e1) and an empty archive
        answer: the row becomes archive, keeps its values and closes the day
        — otherwise it would be re-requested on every run."""
        from backend.db.models.weather_model import WeatherDailyRow, WeatherHourlyRow
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(6.0), hourly=self._hours(6.0), source="forecast")
        m = await self._missing(p["id"])
        assert m.daily and m.hourly
        await self._import(
            p["id"], daily=[WeatherDailyRow(day=self.DAY)],
            hourly=[WeatherHourlyRow(stamp=h.stamp) for h in self._hours()],
        )
        m = await self._missing(p["id"])
        assert (m.daily, m.hourly) == ([], [])
        row = await TestSources()._row(admin_client, p["id"], self.DAY.isoformat())
        assert (row["source"], row["t_mean"]) == ("archive", 6.0)
        hours = (await admin_client.get("/weather/hourly", params={
            "point_id": p["id"], "date_from": self.DAY.isoformat(), "date_to": self.DAY.isoformat()})).json()
        assert len(hours) == 24
        assert {(h["source"], h["temperature"]) for h in hours} == {("archive", 6.0)}

    async def test_an_empty_answer_leaves_a_recent_forecast_alone(self, admin_client, seed_topology):
        """Within ARCHIVE_FINAL_DAYS an empty archive answer means "not
        published yet": no marker is written, the forecast stays a forecast."""
        from backend.db.dao.weather_dao import ARCHIVE_FINAL_DAYS, WeatherDao
        from backend.db.models.weather_model import WeatherDailyRow
        p = await _point(admin_client, seed_topology["branch"])
        today = date.today()
        recent = today - timedelta(days=ARCHIVE_FINAL_DAYS - 1)
        async with async_session_factory() as session:
            dao = WeatherDao(session)
            await dao.import_rows(p["id"], [WeatherDailyRow(day=recent, t_mean=2.0)], [],
                                  source="forecast", today=today)
            await dao.import_rows(p["id"], [WeatherDailyRow(day=recent)], [], today=today)
            await session.commit()
        row = await TestSources()._row(admin_client, p["id"], recent.isoformat())
        assert (row["source"], row["t_mean"]) == ("forecast", 2.0)

    async def _set_updated_at(self, pid, hours: list[int], at: datetime) -> None:
        """Move updated_at of the given hours of DAY (and the daily row) to `at`."""
        import sqlalchemy as sa
        async with async_session_factory() as session:
            for h in hours:
                await session.execute(sa.text(
                    "UPDATE weather_hourly SET updated_at = :at WHERE point_id = :p AND stamp = :s"),
                    {"at": at, "p": pid, "s": datetime.combine(self.DAY, datetime.min.time()) + timedelta(hours=h)})
            await session.execute(sa.text(
                "UPDATE weather_daily SET updated_at = :at WHERE point_id = :p AND day = :d"),
                {"at": at, "p": pid, "d": self.DAY})
            await session.commit()

    async def test_the_lag_boundary_is_by_calendar_date(self, admin_client, seed_topology):
        """Written 23:59 on day + LAG - 1 is still preliminary; 00:00 on
        day + LAG already closes the day."""
        from backend.db.dao.weather_dao import ARCHIVE_LAG_DAYS
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(), hourly=self._hours())
        late_eve = datetime.combine(self.DAY + timedelta(days=ARCHIVE_LAG_DAYS - 1), datetime.max.time())
        await self._set_updated_at(p["id"], list(range(24)), late_eve.replace(microsecond=0))
        m = await self._missing(p["id"])
        assert m.daily and m.hourly
        midnight = datetime.combine(self.DAY + timedelta(days=ARCHIVE_LAG_DAYS), datetime.min.time())
        await self._set_updated_at(p["id"], list(range(24)), midnight)
        m = await self._missing(p["id"])
        assert (m.daily, m.hourly) == ([], [])

    async def test_hourly_counts_only_the_final_hours_of_a_day(self, admin_client, seed_topology):
        """Some hours of one day final, some preliminary: the day closes only
        when at least HOURS_PER_DAY_MIN of them are final."""
        from backend.db.dao.weather_dao import ARCHIVE_LAG_DAYS, HOURS_PER_DAY_MIN
        from backend.db.models.weather_model import DateRange
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], hourly=self._hours())
        await self._written_after(p["id"], ARCHIVE_LAG_DAYS)  # all 24 final
        early = datetime.combine(self.DAY + timedelta(days=1), datetime.min.time())
        too_many = 24 - HOURS_PER_DAY_MIN + 1
        await self._set_updated_at(p["id"], list(range(too_many)), early)
        m = await self._missing(p["id"])
        assert m.hourly == [DateRange(first=self.DAY, last=self.DAY)]
        # Re-finalize one of them: exactly HOURS_PER_DAY_MIN final hours now.
        final = datetime.combine(self.DAY + timedelta(days=ARCHIVE_LAG_DAYS), datetime.min.time())
        await self._set_updated_at(p["id"], [0], final)
        m = await self._missing(p["id"])
        assert m.hourly == []

    async def test_the_import_endpoint_refreshes_updated_at(self, admin_client, seed_topology):
        """A normal archive re-upload over HTTP overwrites a preliminary row
        and moves updated_at, closing the day."""
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day(1.0))
        await self._written_after(p["id"], 1)
        assert (await self._missing(p["id"])).daily
        resp = await admin_client.post("/weather/import", json={
            "point_id": p["id"], "daily": [{"day": self.DAY.isoformat(), "t_mean": 4.5}]})
        assert resp.status_code < 300, resp.text
        assert (await self._missing(p["id"])).daily == []
        row = await TestSources()._row(admin_client, p["id"], self.DAY.isoformat())
        assert (row["source"], row["t_mean"]) == ("archive", 4.5)

    async def test_a_preliminary_day_is_missing_in_the_http_plan(self, admin_client, seed_topology):
        p = await _point(admin_client, seed_topology["branch"])
        await self._import(p["id"], daily=self._day())
        await self._written_after(p["id"], 2)
        plan = (await admin_client.get("/weather/plan", params={
            "branch_id": seed_topology["branch"], "date_from": self.DAY.isoformat(),
            "date_to": self.DAY.isoformat()})).json()
        assert plan["points"][0]["daily"] == [{"first": self.DAY.isoformat(), "last": self.DAY.isoformat()}]
