"""
Automatic weather update: the server fetches the missing days from Open-Meteo.

The manual paths (browser download, file import) stay for an offline server;
this one needs the SERVER to reach archive-api.open-meteo.com and
api.open-meteo.com — directly or through HTTPS_PROXY, which httpx honours.
Each run closes the history gaps, then rewrites the forecast (16 days ahead
and the last week the archive has not published yet). It does exactly what the browser
does (src/domain/weather/openMeteo.ts): per branch, the gaps from
/weather/plan, points in fixed groups of POINTS_PER_REQUEST, one request per
kind and calendar year, stopping ARCHIVE_LAG_DAYS before today.

Settings, lock and status live in the single weather_job row. Timestamps are
written with the application's clock (Europe/Kyiv), not Postgres's now()
(UTC) — the scheduler compares them with datetime.now(); see the long note
in dpd_archive_refresh about the loop the mixed clocks once caused.
"""
import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional

import httpx
import sqlalchemy as sa
from sqlmodel import select

from backend.db.dao.weather_dao import ARCHIVE_LAG_DAYS, WeatherDao
from backend.db.engine import async_session_factory
from backend.db.models.weather_model import (
    WeatherDailyRow,
    WeatherHourlyRow,
    WeatherPoint,
)

logger = logging.getLogger(__name__)

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
#: Gaps closer than this join one request: a request per missing day of a
#: long ragged stretch would be worse than re-reading the few days between.
MERGE_GAP_DAYS = 30
#: The forecast API's maximum horizon; the first days are the reliable ones.
FORECAST_DAYS = 16
#: Past days taken with the forecast: they cover the week the archive has
#: not published yet, until the archive replaces them.
FORECAST_PAST_DAYS = 7
POINTS_PER_REQUEST = 10
# ARCHIVE_LAG_DAYS lives in weather_dao (missing() needs it too).
REQUEST_TIMEOUT_SEC = 180
#: A running job silent for this long is taken to have died.
STALE_SECONDS = 30 * 60
#: After a failed scheduled run the scheduler tries again this long after
#: it ended (automatic update on; manual runs are never retried).
RETRY_AFTER_ERROR_SEC = 3600
#: Failed scheduled attempts per daily cycle (the slot run plus the hourly
#: retries) after which the scheduler waits for the next daily slot.
MAX_FAILED_ATTEMPTS = 3
TRIGGERS = ("auto", "manual")

DAILY_VARS = {
    "temperature_2m_mean": "t_mean",
    "temperature_2m_min": "t_min",
    "temperature_2m_max": "t_max",
    "precipitation_sum": "precipitation",
    "wind_speed_10m_max": "wind_max",
    "shortwave_radiation_sum": "radiation",
    "relative_humidity_2m_mean": "humidity",
    "weather_code": "weather_code",
}
HOURLY_VARS = {
    "temperature_2m": "temperature",
    "relative_humidity_2m": "humidity",
    "wind_speed_10m": "wind_speed",
    "shortwave_radiation": "radiation",
    "precipitation": "precipitation",
    "cloud_cover": "cloud_cover",
    "weather_code": "weather_code",
}

_ENSURE_ROW = "INSERT INTO weather_job (id, status) VALUES (1, 'idle') ON CONFLICT (id) DO NOTHING"


# ── settings and status ─────────────────────────────────────────────────────

async def read_status() -> dict:
    async with async_session_factory() as session:
        await session.execute(sa.text(_ENSURE_ROW))
        await session.commit()
        row = (await session.execute(sa.text(
            """
            SELECT auto_enabled, refresh_time, status, started_at, finished_at, error, result,
                   trigger, failed_attempts,
                   (status = 'running'
                    AND updated_at < now() - make_interval(secs => :stale)) AS is_stale
            FROM weather_job WHERE id = 1
            """
        ), {"stale": STALE_SECONDS})).mappings().one()
    out = dict(row)
    if out.pop("is_stale"):
        out["status"] = "error"
        out["error"] = "Оновлення перервано (процес зупинився)"
        # A dead scheduled run is a failed attempt; acquire() stores it when
        # the next run takes the lock over.
        if out["trigger"] == "auto":
            out["failed_attempts"] += 1
    out.update(next_runs(datetime.now(), out))
    return out


# ── schedule arithmetic (pure) ──────────────────────────────────────────────

def _last_slot(now: datetime, refresh_time: str) -> datetime:
    """The most recent daily slot at or before `now` (local clock)."""
    hour, minute = (int(x) for x in refresh_time.split(":"))
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def next_runs(now: datetime, st: dict) -> dict:
    """When the scheduler will start the update next, from the weather_job
    status (as read_status() returns it) and the local clock.

    next_run_at — the daily slot: the last passed one while it is still owed
    (no run has started since it, so it is at or before `now` and starts on
    the scheduler's next tick), otherwise today's / tomorrow's coming one.

    next_retry_at — while 0 < failed_attempts < MAX_FAILED_ATTEMPTS (a
    scheduled failure adds one; any successful run, scheduled or manual,
    resets it): RETRY_AFTER_ERROR_SEC after the last run ended (finished_at,
    or started_at for a run that died). None while a run is in progress, and
    None when the daily slot comes first — the slot starts a new cycle anyway.

    A FAILED manual run between scheduled attempts keeps the pending retry,
    but it overwrites started_at / finished_at (the row keeps one run), so
    the retry then counts from the manual run's end: never sooner than an
    hour after the failed scheduled attempt, at most that much later.

    Both are None while the automatic update is off."""
    if not st.get("auto_enabled"):
        return {"next_run_at": None, "next_retry_at": None}
    slot = _last_slot(now, st["refresh_time"])
    started = st.get("started_at")
    next_run = slot if started is None or started < slot else slot + timedelta(days=1)
    next_retry = None
    fails = st.get("failed_attempts") or 0
    ended = st.get("finished_at") or started
    if st.get("status") != "running" and 0 < fails < MAX_FAILED_ATTEMPTS and ended is not None:
        retry = ended + timedelta(seconds=RETRY_AFTER_ERROR_SEC)
        if retry <= next_run:
            next_retry = retry
    return {"next_run_at": next_run, "next_retry_at": next_retry}


def due_run(now: datetime, st: dict) -> Optional[str]:
    """What the scheduler should start now: 'slot' (the daily slot is owed —
    a new cycle, the attempt counter starts over), 'retry' (a retry after a
    failed scheduled run is due), or None. Never while a run is in progress
    (a stale one has already been turned into an error by read_status())."""
    if st.get("status") == "running":
        return None
    nxt = next_runs(now, st)
    if nxt["next_run_at"] is not None and nxt["next_run_at"] <= now:
        return "slot"
    if nxt["next_retry_at"] is not None and nxt["next_retry_at"] <= now:
        return "retry"
    return None


async def write_settings(auto_enabled: Optional[bool], refresh_time: Optional[str]) -> dict:
    async with async_session_factory() as session:
        await session.execute(sa.text(_ENSURE_ROW))
        if auto_enabled is not None:
            await session.execute(sa.text("UPDATE weather_job SET auto_enabled = :v WHERE id = 1"),
                                  {"v": auto_enabled})
        if refresh_time is not None:
            await session.execute(sa.text("UPDATE weather_job SET refresh_time = :v WHERE id = 1"),
                                  {"v": refresh_time})
        await session.commit()
    return await read_status()


def _check_trigger(trigger: str, new_cycle: bool) -> None:
    if trigger not in TRIGGERS:
        raise ValueError(f"unknown trigger {trigger!r}")
    if new_cycle and trigger != "auto":
        raise ValueError("only a scheduled run starts a new cycle")


async def acquire(*, trigger: str, new_cycle: bool = False) -> Optional[datetime]:
    """Atomically claim the job. Returns the run's identity — the started_at
    it wrote, to be handed to _finalize — or None if one is already running.

    trigger: 'auto' (the scheduler) or 'manual' (the «run now» button).
    new_cycle: a scheduled run for a new daily slot — the failed attempt
    counter starts over. Taking over a dead scheduled run counts it as a
    failed attempt (it never reached _finalize)."""
    _check_trigger(trigger, new_cycle)
    async with async_session_factory() as session:
        await session.execute(sa.text(_ENSURE_ROW))
        started = datetime.now()
        claimed = (await session.execute(sa.text(
            """
            UPDATE weather_job
            SET status = 'running', started_at = :started, updated_at = now(),
                finished_at = NULL, error = NULL, result = NULL, trigger = :trigger,
                failed_attempts = CASE
                    WHEN CAST(:new_cycle AS boolean) THEN 0
                    WHEN status = 'running' AND trigger = 'auto' THEN failed_attempts + 1
                    ELSE failed_attempts END
            WHERE id = 1
              AND (status <> 'running' OR updated_at < now() - make_interval(secs => :stale))
            RETURNING id
            """
        ), {"started": started, "stale": STALE_SECONDS,
            "trigger": trigger, "new_cycle": new_cycle})).scalar() is not None
        await session.commit()
        return started if claimed else None


async def _heartbeat() -> None:
    async with async_session_factory() as session:
        await session.execute(sa.text(
            "UPDATE weather_job SET updated_at = now() WHERE id = 1 AND status = 'running'"
        ))
        await session.commit()


async def _current_started() -> Optional[datetime]:
    async with async_session_factory() as session:
        return (await session.execute(sa.text(
            "SELECT started_at FROM weather_job WHERE id = 1 AND status = 'running'"
        ))).scalar()


async def _finalize(status: str, error: Optional[str], result: Optional[str],
                    started: Optional[datetime]) -> None:
    # Only closes the run that `started` identifies, still RUNNING: a process
    # that hung past STALE_SECONDS and woke up after its lock was taken over
    # must not write over the run that replaced it (status, counter and all).
    # The counter: a scheduled failure adds one; any success (scheduled or
    # manual) resets it, which also cancels a pending retry; a failed manual
    # run leaves it as it is.
    async with async_session_factory() as session:
        await session.execute(sa.text(
            """
            UPDATE weather_job SET status = :status, error = :error, result = :result,
                   finished_at = :finished, updated_at = now(),
                   failed_attempts = CASE
                       WHEN NOT CAST(:failed AS boolean) THEN 0
                       WHEN trigger = 'auto' THEN failed_attempts + 1
                       ELSE failed_attempts END
            WHERE id = 1 AND status = 'running' AND started_at = :started
            """
        ), {"status": status, "error": error, "result": result, "finished": datetime.now(),
            "failed": status == "error", "started": started})
        await session.commit()


# ── what to ask for ─────────────────────────────────────────────────────────

def plan_requests(gaps: list[dict], last_day: date) -> list[dict]:
    """Requests that close the gaps — the same plan the browser builds
    (planRequests in src/domain/weather/openMeteo.ts).

    Points go in fixed groups of POINTS_PER_REQUEST by their position in the
    id-sorted list. Within a group, the gaps of all its points are merged
    into segments (runs closer than MERGE_GAP_DAYS join one segment), and each
    segment is asked for only for the points that have a gap in it. One old
    missing day therefore costs a request for that day, not a re-download of
    everything since then for the whole group. Segments are cut into
    calendar years and clipped to last_day."""
    out = []
    for kind in ("daily", "hourly"):
        for g in range(0, len(gaps), POINTS_PER_REQUEST):
            runs = []
            for i in range(g, min(g + POINTS_PER_REQUEST, len(gaps))):
                for r in gaps[i][kind]:
                    if r.first <= last_day:
                        runs.append((r.first, min(r.last, last_day), i))
            runs.sort()
            segments: list[list] = []  # [first, last, {indexes}]
            for first, last, i in runs:
                if segments and (first - segments[-1][1]).days <= MERGE_GAP_DAYS:
                    seg = segments[-1]
                    seg[1] = max(seg[1], last)
                    seg[2].add(i)
                else:
                    segments.append([first, last, {i}])
            for first, last, idx in segments:
                for y in range(first.year, last.year + 1):
                    out.append({
                        "kind": kind, "indexes": sorted(idx),
                        "start": first if y == first.year else date(y, 1, 1),
                        "end": last if y == last.year else date(y, 12, 31),
                    })
    return out


def archive_params(points: list[WeatherPoint], kind: str, start: date, end: date) -> dict:
    return {
        "latitude": ",".join(f"{p.latitude:.5f}" for p in points),
        "longitude": ",".join(f"{p.longitude:.5f}" for p in points),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        kind: ",".join(DAILY_VARS if kind == "daily" else HOURLY_VARS),
        "timezone": "Europe/Kyiv",
        "wind_speed_unit": "ms",
    }


def forecast_params(points: list[WeatherPoint]) -> dict:
    return {
        "latitude": ",".join(f"{p.latitude:.5f}" for p in points),
        "longitude": ",".join(f"{p.longitude:.5f}" for p in points),
        "daily": ",".join(DAILY_VARS),
        "hourly": ",".join(HOURLY_VARS),
        "timezone": "Europe/Kyiv",
        "wind_speed_unit": "ms",
        "past_days": FORECAST_PAST_DAYS,
        "forecast_days": FORECAST_DAYS,
    }


def parse_locations(payload: Any) -> list[dict]:
    """Open-Meteo JSON (one location or a list) → per location rows."""
    locations = payload if isinstance(payload, list) else [payload]
    out = []
    for loc in locations:
        if isinstance(loc, dict) and loc.get("error"):
            raise RuntimeError(f"Open-Meteo: {loc.get('reason') or 'помилка'}")
        daily, hourly = [], []
        block = loc.get("daily")
        if block:
            for i, t in enumerate(block["time"]):
                daily.append(WeatherDailyRow(
                    day=date.fromisoformat(t[:10]),
                    **{dst: (block.get(src) or [None] * len(block["time"]))[i]
                       for src, dst in DAILY_VARS.items()},
                ))
        block = loc.get("hourly")
        if block:
            for i, t in enumerate(block["time"]):
                hourly.append(WeatherHourlyRow(
                    stamp=datetime.fromisoformat(t),
                    **{dst: (block.get(src) or [None] * len(block["time"]))[i]
                       for src, dst in HOURLY_VARS.items()},
                ))
        out.append({"daily": daily, "hourly": hourly})
    return out


# ── the run ─────────────────────────────────────────────────────────────────

async def _branch_ids() -> list[int]:
    async with async_session_factory() as session:
        return list((await session.execute(
            select(WeatherPoint.branch_id).distinct().order_by(WeatherPoint.branch_id)
        )).scalars())


#: Waits before each retry of a refused request, seconds. Open-Meteo answers
#: "The service is overloaded" (and 429 when a minute's quota is spent) to a
#: burst of heavy requests — a first multi-year load is exactly that.
RETRY_DELAYS_SEC = (10, 30, 60, 120)
#: Pause between requests, so a run does not itself cause the overload.
REQUEST_PAUSE_SEC = 1.0
_TRANSIENT_STATUS = {429, 500, 502, 503, 504}
_TRANSIENT_WORDS = ("overload", "too many", "limit exceeded", "try again")

# Indirection for tests: they replace it to run without waiting.
_sleep = asyncio.sleep


class _Transient(Exception):
    """A refusal worth retrying: overload, rate limit, a dropped connection."""


async def _get_once(client: httpx.AsyncClient, url: str, params: dict) -> list[dict]:
    try:
        resp = await client.get(url, params=params)
    except (httpx.TimeoutException, httpx.RemoteProtocolError, httpx.ReadError) as e:
        raise _Transient(f"{e.__class__.__name__}: {e}") from e
    try:
        payload = resp.json()
    except ValueError:
        if resp.status_code in _TRANSIENT_STATUS:
            raise _Transient(f"HTTP {resp.status_code}")
        resp.raise_for_status()
        raise
    if resp.status_code != 200:
        reason = str(payload.get("reason", "")) if isinstance(payload, dict) else ""
        if resp.status_code in _TRANSIENT_STATUS or any(w in reason.lower() for w in _TRANSIENT_WORDS):
            raise _Transient(f"Open-Meteo: {reason or f'HTTP {resp.status_code}'}")
        parse_locations(payload)  # raises with Open-Meteo's own reason
        resp.raise_for_status()
    return parse_locations(payload)


async def _get(client: httpx.AsyncClient, url: str, params: dict) -> list[dict]:
    """GET with retries on transient refusals; the last one is raised as is.
    A permanent refusal (a bad parameter, say) is raised at once."""
    await _sleep(REQUEST_PAUSE_SEC)
    for attempt, delay in enumerate((*RETRY_DELAYS_SEC, None)):
        try:
            return await _get_once(client, url, params)
        except _Transient as e:
            if delay is None:
                raise RuntimeError(f"{e} (після {attempt + 1} спроб)") from e
            logger.warning("Open-Meteo refused (%s), retry %d in %ss", e, attempt + 1, delay)
            await _heartbeat()
            await _sleep(delay)
    raise AssertionError("unreachable")


async def _store(point_id: int, loc: dict, source: str, today: date) -> tuple[int, int]:
    async with async_session_factory() as session:
        d, h = await WeatherDao(session).import_rows(
            point_id, loc["daily"], loc["hourly"], source=source, today=today,
        )
        await session.commit()
    return d, h


async def _refresh_branch(client: httpx.AsyncClient, branch_id: int, today: date) -> dict:
    """History gaps first, then the forecast. Counts of rows written."""
    counts = {"ad": 0, "ah": 0, "fd": 0, "fh": 0}
    async with async_session_factory() as session:
        dao = WeatherDao(session)
        points = list((await session.execute(
            select(WeatherPoint).where(WeatherPoint.branch_id == branch_id).order_by(WeatherPoint.id)
        )).scalars())
        first, last = await dao.archive_range(branch_id)
    if not points:
        return counts

    if first is not None:
        last = min(last, today - timedelta(days=1))
        async with async_session_factory() as session:
            missing = {m.point_id: m for m in await WeatherDao(session).missing(
                [p.id for p in points], first, last)}
        gaps = [{"daily": missing[p.id].daily, "hourly": missing[p.id].hourly} for p in points]
        for req in plan_requests(gaps, today - timedelta(days=ARCHIVE_LAG_DAYS)):
            group = [points[i] for i in req["indexes"]]
            locs = await _get(client, ARCHIVE_URL, archive_params(group, req["kind"], req["start"], req["end"]))
            for point, loc in zip(group, locs):
                d, h = await _store(point.id, loc, "archive", today)
                counts["ad"] += d
                counts["ah"] += h
            await _heartbeat()

    for g in range(0, len(points), POINTS_PER_REQUEST):
        group = points[g:g + POINTS_PER_REQUEST]
        for point, loc in zip(group, await _get(client, FORECAST_URL, forecast_params(group))):
            d, h = await _store(point.id, loc, "forecast", today)
            counts["fd"] += d
            counts["fh"] += h
        await _heartbeat()
    return counts


async def execute_locked(today: Optional[date] = None, transport: Optional[httpx.AsyncBaseTransport] = None,
                         started: Optional[datetime] = None) -> None:
    """The run itself; the caller holds the lock (acquire()). `started` is
    what acquire() returned; without it the run takes the started_at of the
    running job as its identity right away, while it still holds the lock."""
    today = today or date.today()
    if started is None:
        started = await _current_started()
    status, error, result = "done", None, None
    total = {"ad": 0, "ah": 0, "fd": 0, "fh": 0}
    failures = []
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SEC, transport=transport) as client:
            for branch_id in await _branch_ids():
                try:
                    for k, v in (await _refresh_branch(client, branch_id, today)).items():
                        total[k] += v
                except Exception as e:  # one branch must not stop the others
                    logger.exception("Weather update failed for branch %s", branch_id)
                    failures.append(f"філія {branch_id}: {e.__class__.__name__}: {e}"[:500])
        # History, then forecast: daily / hourly rows written.
        result = f"{total['ad']} / {total['ah']}; прогноз {total['fd']} / {total['fh']}"
        if failures:
            status, error = "error", "; ".join(failures)[:2000]
    except Exception as e:
        logger.exception("Weather update failed")
        status, error = "error", f"{e.__class__.__name__}: {e}"[:2000]
    finally:
        try:
            await _finalize(status, error, result, started)
        except Exception:
            logger.exception("Failed to persist the weather update state")
    logger.info("Weather update: %s, %s", status, result)


async def run_refresh(*, trigger: str, new_cycle: bool = False, **kwargs) -> bool:
    """Claim the lock and run. False if one is already running."""
    started = await acquire(trigger=trigger, new_cycle=new_cycle)
    if started is None:
        return False
    await execute_locked(started=started, **kwargs)
    return True


#: Detached runs, kept referenced so the event loop does not drop them.
_background: set[asyncio.Task] = set()


async def start_in_background(*, trigger: str, new_cycle: bool = False) -> bool:
    """For the «update now» button and the scheduler: claim the lock here,
    so a running job is reported at once (False), then run detached and let
    the caller return. See acquire() for trigger / new_cycle."""
    started = await acquire(trigger=trigger, new_cycle=new_cycle)
    if started is None:
        return False
    task = asyncio.create_task(execute_locked(started=started))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return True
