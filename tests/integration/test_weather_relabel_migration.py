"""Migration b8d2f4a6c0e1 on archive rows stored before WeatherDao waited for
ARCHIVE_LAG_DAYS.

The test schema is built from the models; the migration's real upgrade() is
run (op bound to the test connection) on rows planted the way the old code
stored them.
"""
import importlib.util
from datetime import date, datetime
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from backend.db.engine import async_session_factory
from backend.db.models.grmu_branch_model import GrmuBranch
from backend.db.models.weather_model import WeatherPoint

MIGRATION = (
    Path(__file__).parents[2]
    / "backend/db/alembic/versions/b8d2f4a6c0e1_weather_relabel_early_archive.py"
)
# What e7a9c3d1f4b2 stamped on every row stored before it.
LEGACY_UPDATED = datetime(2026, 11, 8, 12, 0)


def _load():
    spec = importlib.util.spec_from_file_location("weather_relabel_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migration = _load()


async def _point() -> int:
    async with async_session_factory() as session:
        branch = GrmuBranch(name="Branch relabel")
        session.add(branch)
        await session.flush()
        point = WeatherPoint(branch_id=branch.id, name="GRS relabel", latitude=47.8, longitude=35.1)
        session.add(point)
        await session.commit()
        return point.id


def _upgrade(sync_conn) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        migration.upgrade()


async def _migrate():
    async with async_session_factory() as session:
        conn = await session.connection()
        await conn.run_sync(_upgrade)
        await session.commit()


async def _daily(point: int, day: date, updated: datetime, source="archive", t_mean=1.5):
    async with async_session_factory() as session:
        await session.execute(text(
            "INSERT INTO weather_daily (point_id, day, t_mean, source, created_at, updated_at) "
            "VALUES (:p, :d, :t, :s, :u, :u)"
        ), {"p": point, "d": day, "t": t_mean, "s": source, "u": updated})
        await session.commit()


async def _hourly(point: int, stamp: datetime, updated: datetime, source="archive", temperature=2.0):
    async with async_session_factory() as session:
        await session.execute(text(
            "INSERT INTO weather_hourly (point_id, stamp, temperature, source, created_at, updated_at) "
            "VALUES (:p, :s, :t, :src, :u, :u)"
        ), {"p": point, "s": stamp, "t": temperature, "src": source, "u": updated})
        await session.commit()


async def _sources(table: str, key: str) -> dict:
    async with async_session_factory() as session:
        rows = (await session.execute(text(f"SELECT {key}, source FROM {table}"))).all()
    return {r[0]: r[1] for r in rows}


async def test_daily_early_archive_rows_become_forecast(clean_db):
    point = await _point()
    early = date(2026, 12, 15)          # after the re-fetch range: lag rule only
    final = date(2026, 10, 20)          # before the range, written 7 days later
    legacy = date(2026, 11, 1)          # first day of the range, pre-e7a9c3d1f4b2 row
    in_range = date(2026, 11, 20)       # in the range, written 10 days later
    before_range = date(2026, 10, 25)   # before the range, legacy stamp (14 days later)
    marker_range = date(2026, 11, 3)
    marker_early = date(2026, 12, 16)
    forecast = date(2026, 11, 25)
    await _daily(point, early, datetime(2026, 12, 16, 10))           # 1 day after
    await _daily(point, final, datetime(2026, 10, 27, 0, 5))         # exactly 7 days after
    await _daily(point, legacy, LEGACY_UPDATED)
    await _daily(point, in_range, datetime(2026, 11, 30, 9))
    await _daily(point, before_range, LEGACY_UPDATED)
    await _daily(point, marker_range, LEGACY_UPDATED, t_mean=None)   # empty marker
    await _daily(point, marker_early, datetime(2026, 12, 17), t_mean=None)
    await _daily(point, forecast, datetime(2026, 12, 9), source="forecast")
    async with async_session_factory() as session:
        before = (await session.execute(text(
            "SELECT day, updated_at FROM weather_daily ORDER BY day"))).all()

    await _migrate()

    assert await _sources("weather_daily", "day") == {
        early: "forecast",
        final: "archive",
        legacy: "forecast",
        in_range: "forecast",
        before_range: "archive",
        marker_range: "archive",
        marker_early: "archive",
        forecast: "forecast",
    }
    async with async_session_factory() as session:
        after = (await session.execute(text(
            "SELECT day, updated_at FROM weather_daily ORDER BY day"))).all()
    assert after == before  # updated_at untouched


async def test_hourly_early_archive_rows_become_forecast(clean_db):
    point = await _point()
    early = datetime(2026, 12, 15, 23)
    final = datetime(2026, 10, 20, 0)
    in_range = datetime(2026, 12, 10, 23)   # last day of the range, written 9 days later
    marker = datetime(2026, 11, 3, 5)       # empty marker in the range
    forecast = datetime(2026, 11, 25, 7)
    await _hourly(point, early, datetime(2026, 12, 16, 10))   # 1 day after
    await _hourly(point, final, datetime(2026, 10, 27, 0, 5))  # 7 days after
    await _hourly(point, in_range, datetime(2026, 12, 19, 8))
    await _hourly(point, marker, LEGACY_UPDATED, temperature=None)
    await _hourly(point, forecast, datetime(2026, 12, 9), source="forecast")

    await _migrate()

    assert await _sources("weather_hourly", "stamp") == {
        early: "forecast", final: "archive", in_range: "forecast",
        marker: "archive", forecast: "forecast",
    }


async def test_boundaries_and_partial_rows(clean_db):
    """The inclusive upper bound of the re-fetch range, a row before the
    range one day short of the lag, and hourly/daily rows whose first value
    column is NULL while another one is set."""
    point = await _point()
    upper = date(2026, 12, 10)          # last day of the range, written 15 days later
    short_lag = date(2026, 10, 10)      # before the range, written 6 days later
    after_upper = date(2026, 12, 11)    # past the range, written 8 days later: final
    await _daily(point, upper, datetime(2026, 12, 25, 9))
    await _daily(point, short_lag, datetime(2026, 10, 16, 23, 59))
    await _daily(point, after_upper, datetime(2026, 12, 19, 0, 1))
    partial_day = date(2026, 11, 12)
    async with async_session_factory() as session:
        await session.execute(text(
            "INSERT INTO weather_daily (point_id, day, precipitation, source, created_at, updated_at) "
            "VALUES (:p, :d, 0.4, 'archive', :u, :u)"
        ), {"p": point, "d": partial_day, "u": LEGACY_UPDATED})
        partial_hour = datetime(2026, 11, 12, 6)
        await session.execute(text(
            "INSERT INTO weather_hourly (point_id, stamp, temperature, humidity, source, created_at, updated_at) "
            "VALUES (:p, :s, NULL, 81, 'archive', :u, :u)"
        ), {"p": point, "s": partial_hour, "u": LEGACY_UPDATED})
        await session.commit()

    await _migrate()

    assert await _sources("weather_daily", "day") == {
        upper: "forecast", short_lag: "forecast", after_upper: "archive", partial_day: "forecast",
    }
    assert await _sources("weather_hourly", "stamp") == {partial_hour: "forecast"}


async def test_migration_is_idempotent(clean_db):
    point = await _point()
    await _daily(point, date(2026, 11, 20), datetime(2026, 11, 21))
    await _daily(point, date(2026, 10, 20), datetime(2026, 10, 27, 0, 5))   # final, stays
    await _daily(point, date(2026, 11, 3), LEGACY_UPDATED, t_mean=None)     # marker, stays
    await _hourly(point, datetime(2026, 11, 20, 3), datetime(2026, 11, 21))
    await _migrate()
    first = (await _sources("weather_daily", "day"), await _sources("weather_hourly", "stamp"))
    await _migrate()
    second = (await _sources("weather_daily", "day"), await _sources("weather_hourly", "stamp"))
    assert first == second
    assert second[0] == {
        date(2026, 11, 20): "forecast", date(2026, 10, 20): "archive", date(2026, 11, 3): "archive",
    }
    assert second[1] == {datetime(2026, 11, 20, 3): "forecast"}
