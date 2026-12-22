"""Shared helpers for the single-row `update_job` lock.

The hostlib-update job state lives in the `update_job` table (id=1) so that all
uvicorn workers *and* the standalone scheduler process share one consistent view:
who is running, the duplicate-update guard, per-LUMG progress, and the crash
heartbeat all agree regardless of which process handles a given request.

Both the HTTP API (`root_ep.py`) and the file-arrival poller
(`scheduler_runner.py`) acquire the same lock through this module, so a manual
update and a poll-triggered update can never run at the same time.
"""
import asyncio
import json
import logging
import uuid
from typing import Awaitable, Callable

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from backend.db.engine import async_session_factory

logger = logging.getLogger(__name__)

# How often the running worker writes a heartbeat (and flushes per-LUMG progress).
HEARTBEAT_SEC = 1.5
# If the heartbeat is older than this, the job is treated as crashed: a new update
# may take it over, and /status reports it as an error instead of a stuck "running".
# Generous so that a legitimately long update is never mistaken for a dead one.
STALE_SECONDS = 300
#: Where in `progress` the reasons are kept, {lumg_id: text}, beside the
#: per-LUMG states: the JSON column carries both, and /status gives them out
#: apart, as `lumgs` and `lumg_errors`.
ERRORS_KEY = "_errors"
#: The length of update_job.error.
_ERROR_LENGTH = 2000


def outcome(progress: dict) -> tuple[str, str | None]:
    """The job's final status from what its LUMGs came to: "done" when every
    one was read and nothing is said about any; "error" when every one
    failed; "partial" otherwise. With a short summary for `error`."""
    said = progress.get(ERRORS_KEY) or {}
    states = {str(k): v for k, v in progress.items() if k != ERRORS_KEY}
    bad = [k for k, v in states.items() if v == "error"]
    if not bad and not said:
        return "done", None
    status_ = "error" if states and len(bad) == len(states) else "partial"
    if bad:
        summary = f"Не оновлено ЛУМГ: {len(bad)} з {len(states)}."
        reasons = {said.get(k) for k in bad}
        if len(reasons) == 1 and None not in reasons:
            summary += " " + reasons.pop()
    else:
        summary = f"Оновлено із зауваженнями ЛУМГ: {len(said)} з {len(states)}."
    return status_, summary[:_ERROR_LENGTH]


def _split(progress: dict | None) -> tuple[dict, dict]:
    progress = dict(progress or {})
    said = progress.pop(ERRORS_KEY, None)
    return progress, said if isinstance(said, dict) else {}


async def acquire(lumg_id: int | None = None) -> str | None:
    """Atomically claim the job. Returns a RUN TOKEN when claimed and None when
    one is already running (and not stale) — truthy/falsy either way, so
    `if not await acquire()` still reads the same.

    The token is what makes ownership checkable. A stale lock may be taken
    over, so "is a job running" cannot answer "is MY job still running", and
    heartbeat/finalize need the second question. It is stored on the row and
    every later write matches on it.

    Atomic at the DB level, so two processes can never both win."""
    token = uuid.uuid4().hex
    async with async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE update_job
                SET status = 'running',
                    started_at = now(),
                    updated_at = now(),
                    finished_at = NULL,
                    error = NULL,
                    lumg_id = :lumg_id,
                    run_token = :token,
                    progress = '{}'::jsonb
                WHERE id = 1
                  AND (status <> 'running'
                       OR updated_at < now() - make_interval(secs => :stale))
                RETURNING id
                """
            ),
            {"lumg_id": lumg_id, "stale": STALE_SECONDS, "token": token},
        )
        acquired = result.scalar() is not None
        await session.commit()
        return token if acquired else None


async def heartbeat(progress: dict, token: str | None = None) -> None:
    """Flush progress + bump the heartbeat. No-op if THIS run is no longer the
    one holding the lock — it was reset, or a stale takeover replaced it — so
    it can neither resurrect a finished job nor keep another run's lock warm."""
    async with async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                UPDATE update_job
                SET progress = CAST(:progress AS jsonb), updated_at = now()
                WHERE id = 1 AND status = 'running'
                  -- CAST, not `::text`: asyncpg cannot infer a bare
                  -- parameter's type in an IS NULL test, and SQLAlchemy's
                  -- text() reads `::` as the start of another bind param.
                  AND (CAST(:token AS text) IS NULL
                       OR run_token = CAST(:token AS text))
                """
            ),
            {"progress": json.dumps(progress), "token": token},
        )
        await session.commit()


async def finalize(
    status_: str, error: str | None, progress: dict, token: str | None = None
) -> None:
    """Close out THIS run, identified by the token acquire() handed back.

    acquire() lets a stale lock be taken over, so a process that hung past
    STALE_SECONDS and then woke up would otherwise write its own 'done' over
    the run that replaced it — after which the next acquire() succeeds and two
    hostlib updates run at once, the exact thing this module exists to stop.
    Matching on status alone cannot tell the two runs apart: both are running.
    """
    async with async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                UPDATE update_job
                SET status = :status,
                    error = :error,
                    progress = CAST(:progress AS jsonb),
                    finished_at = now(),
                    updated_at = now()
                WHERE id = 1 AND status = 'running'
                  -- CAST, not `::text`: asyncpg cannot infer a bare
                  -- parameter's type in an IS NULL test, and SQLAlchemy's
                  -- text() reads `::` as the start of another bind param.
                  AND (CAST(:token AS text) IS NULL
                       OR run_token = CAST(:token AS text))
                """
            ),
            {"status": status_, "error": error[:_ERROR_LENGTH] if error else error,
             "progress": json.dumps(progress), "token": token},
        )
        await session.commit()


async def read() -> dict:
    """Read job state for the API. Maps the DB row to the shape the frontend
    expects (`lumgs` = per-LUMG progress) and downgrades a stale 'running' to an
    error so the UI never gets stuck."""
    async with async_session_factory() as session:
        row = (
            await session.execute(
                sa.text(
                    """
                    SELECT status, started_at, finished_at, error, lumg_id, progress,
                           (status = 'running'
                            AND updated_at < now() - make_interval(secs => :stale)) AS is_stale
                    FROM update_job WHERE id = 1
                    """
                ),
                {"stale": STALE_SECONDS},
            )
        ).mappings().first()

    if row is None:
        return {"status": "idle", "started_at": None, "finished_at": None,
                "error": None, "lumg_id": None, "lumgs": {}, "lumg_errors": {}}

    lumgs, said = _split(row["progress"])
    if row["is_stale"]:
        return {
            "status": "error",
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "error": "Оновлення перервано (процес зупинився)",
            "lumg_id": row["lumg_id"],
            "lumgs": lumgs,
            "lumg_errors": said,
        }

    return {
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "error": row["error"],
        "lumg_id": row["lumg_id"],
        "lumgs": lumgs,
        "lumg_errors": said,
    }


async def run_job(
    work: Callable[[object, dict], Awaitable[None]], token: str | None = None
) -> None:
    """Run `work(session, progress)` with a heartbeat that flushes progress to the
    DB and records the terminal state. The lock must already be acquired, and
    `token` is what acquire() returned — without it this run cannot prove the
    lock is still its own.

    The final status is the work's own (see outcome): an update that read
    nothing for some LUMG is not "done". An exception makes it "error"."""
    progress: dict = {}
    stop = asyncio.Event()

    async def _beat():
        while not stop.is_set():
            try:
                await heartbeat(dict(progress), token)
            except Exception:
                logger.warning("Heartbeat persist failed", exc_info=True)
            try:
                await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_SEC)
            except asyncio.TimeoutError:
                pass

    hb = asyncio.create_task(_beat())
    result_status, error = "done", None
    try:
        async with async_session_factory() as session:
            await work(session, progress)
        result_status, error = outcome(progress)
    except Exception as e:
        result_status = "error"
        # Not the statement nor its values: they would reach the screen.
        error = (f"Помилка бази даних ({e.__class__.__name__})"
                 if isinstance(e, SQLAlchemyError) else str(e) or e.__class__.__name__)
        logger.error(f"Update job failed: {e}", exc_info=True)
    finally:
        stop.set()
        try:
            await hb
        except Exception:
            pass
        try:
            await finalize(result_status, error, dict(progress), token)
        except Exception:
            logger.error("Failed to persist final job state", exc_info=True)


async def run_guarded_update(
    work: Callable[[object, dict], Awaitable[None]], lumg_id: int | None = None
) -> bool:
    """Claim the lock and run `work` under heartbeat/finalize. Returns False
    immediately (without running) if another update is already in progress."""
    token = await acquire(lumg_id)
    if token is None:
        return False
    await run_job(work, token)
    return True
