import asyncio
import errno
import logging
import os
import re
import shutil
import time
from collections import defaultdict
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

logger = logging.getLogger(__name__)

from backend.db.dao.daily_archive_dao import DailyArchiveDao
from backend.db.dao.edit_archive_dao import EditArchiveDao
from backend.db.dao.hourly_archive_dao import HourlyArchiveDao
from backend.db.dao.param_dao import ParamDao
from backend.db.dao.sys_archive_dao import SysArchiveDao
from backend.db.engine import async_session_factory, update_session_factory
from backend.db.models import (
    DAILY_ARCHIVE_CONSTRAINT,
    HOURLY_ARCHIVE_CONSTRAINT,
    EDIT_ARCHIVE_CONSTRAINT,
    SYS_ARCHIVE_CONSTRAINT,
    PARAM_CONSTRAINT,
)
from backend.db.models.lumg_model import LumgDataPath, LumgEisCode
from backend.hl_engine.daily_engine import DailyEngine
from backend.utils.path_utils import resolve_stored_path
from backend.hl_engine.edit_engine import EditEngine
from backend.hl_engine.hourly_engine import HourlyEngine
from backend.hl_engine.param_engine import ParamEngine
from backend.hl_engine.sys_engine import SysEngine
from backend.hl_engine.update_job_lock import ERRORS_KEY, STALE_SECONDS
from backend.settings import backend_settings
from utils.files_utils import UnzipUtils, all_zips


def _cleanup_orphan_temp_dirs():
    """Remove leftover __temp_*__ dirs from previous crashes or force-kills.

    ONLY safe to call while holding the update lock: an extraction in progress
    owns a temp dir under the same root, and deleting it out from under the
    writer corrupts that run (it used to, from the API's startup hook running
    in all 8 uvicorn workers — the scheduler's extraction died with
    FileExistsError as the directory vanished between mkdir and the isdir
    recheck inside os.makedirs).

    Belt and braces for the one case the lock does not cover — a stale lock
    taken over while the previous holder is somehow still alive — dirs younger
    than the lock's stale window are left alone. An orphan is by definition
    older than that; a live extraction never is."""
    hostlibs_root = os.path.join(os.getcwd(), "hostlibs")
    if not os.path.exists(hostlibs_root):
        return
    cutoff = time.time() - STALE_SECONDS
    for name in os.listdir(hostlibs_root):
        if name.startswith("__temp_") and name.endswith("__"):
            path = os.path.join(hostlibs_root, name)
            try:
                if os.path.getmtime(path) > cutoff:
                    logger.debug(f"Temp dir {path} is recent — leaving it alone")
                    continue
                shutil.rmtree(path)
                logger.info(f"Cleaned up orphan temp dir: {path}")
            except FileNotFoundError:
                pass  # another sweep got there first
            except Exception as e:
                logger.warning(f"Failed to clean orphan temp dir {path}: {e}")


async def update_archive(
    archive_gen, dao, constraint_list: list, session, overwrite_on: str | None = None
) -> int:
    """How many records the files held."""
    all_records = []
    async for archives_list in archive_gen:
        all_records.extend(archives_list)
    overwritten = await dao(session=session).bulk_upsert_via_copy(
        all_records, constraint_list, overwrite_on=overwrite_on
    )
    if overwritten:
        logger.info(
            "%s: %d рядків перезаписано іншим значенням %s",
            dao.__name__, overwritten, overwrite_on,
        )
    return len(all_records)


async def update_worker(
    engine, path: str, archive_dao, constraint, chunk_size: int, session: AsyncSession,
    lumg_id: int = 1, overwrite_on: str | None = None,
) -> int:
    archive_engine = engine(path=path, chunk_size=chunk_size, session=session, lumg_id=lumg_id)
    archives_gen = archive_engine.read()
    return await update_archive(archives_gen, archive_dao, constraint, session, overwrite_on)


# The last column: daily and hourly rows are keyed by (line_id, period), events
# by (line_id, period, sys_type_id), and a later import whose volume differs
# replaces the row. The source re-exports the same records with the last
# float32 bit changed, which used to pile up as duplicates while volume was
# part of the key.
WORKERS = [
    (DailyEngine,  DailyArchiveDao,  DAILY_ARCHIVE_CONSTRAINT,  "volume"),
    (HourlyEngine, HourlyArchiveDao, HOURLY_ARCHIVE_CONSTRAINT, "volume"),
    (EditEngine,   EditArchiveDao,   EDIT_ARCHIVE_CONSTRAINT,   None),
    (SysEngine,    SysArchiveDao,    SYS_ARCHIVE_CONSTRAINT,    "volume"),
    (ParamEngine,  ParamDao,         PARAM_CONSTRAINT,          None),
]


async def _run_engine(
    engine, path, archive_dao, constraint, chunk_size, lumg_id_val, overwrite_on
) -> int:
    """Run a single engine in its own session."""
    async with update_session_factory() as worker_session:
        return await update_worker(
            engine, path, archive_dao, constraint, chunk_size, worker_session,
            lumg_id_val, overwrite_on,
        )


async def _run_all_engines_parallel(path: str, lumg_id_val: int, chunk_size: int) -> int:
    """Run all 5 archive engines in parallel for one (path, lumg_id) pair.
    How many records they read."""
    return sum(await asyncio.gather(*[
        _run_engine(engine, path, archive_dao, constraint, chunk_size, lumg_id_val, overwrite_on)
        for engine, archive_dao, constraint, overwrite_on in WORKERS
    ]))


#: How long a look at a folder may take. A share that stopped answering hangs
#: os.walk for as long as the mount waits, and nothing else tells that apart.
LOOK_SECONDS = 60

# A folder named like an EIC code: capitals and digits, at least one of each —
# a year or a month folder is digits alone, and a source's own folder is not
# in capitals.
_EIS_LIKE = re.compile(r"^(?=.*[A-Z])(?=.*\d)[A-Z0-9]{6,}$")
#: How many names a reason lists.
_SHOW = 5


class NoActivePath(RuntimeError):
    """Nothing to read: no active path for what was asked."""


def look_at(path: str) -> tuple[str | None, list[str]]:
    """(why the folder cannot be read, or None; the archives in it).
    Blocking — run in a thread."""
    if not os.path.isdir(path):
        return "missing", []
    try:
        os.listdir(path)
    except OSError:
        return "unreadable", []
    return None, all_zips(path)


def shown_path(stored: str, resolved: str) -> str:
    """The path as the administrator typed it, and where it led."""
    text = f"«{stored}»"
    return text if str(stored) == str(resolved) else f"{text} (на сервері: «{resolved}»)"


def path_problem(why: str, shown: str) -> str:
    return {
        "missing": f"Папку {shown} не знайдено або вона недоступна із сервера.",
        "unreadable": f"Немає доступу до папки {shown}: сервер не може прочитати її вміст.",
        "silent": f"Папка {shown} не відповідає — мабуть, мережевий диск недоступний.",
        "empty": f"У папці {shown} немає архівів (*.zip).",
    }[why]


def _names(items, show: int = _SHOW) -> str:
    items = list(items)
    rest = len(items) - show
    return ", ".join(items[:show]) + (f" та ще {rest}" if rest > 0 else "")


def failure_reason(exc: BaseException) -> str:
    """What went wrong, short enough for the screen: neither SQL nor the values
    of a row, which may hold passwords. The traceback goes to the log."""
    if isinstance(exc, SQLAlchemyError):
        text = f"помилка бази даних ({type(exc).__name__})"
    elif isinstance(exc, PermissionError):
        text = (f"немає прав на читання «{os.path.basename(exc.filename)}»"
                if exc.filename else "немає прав на читання файлів")
    elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        text = "на диску сервера закінчилося місце"
    elif isinstance(exc, OSError):
        text = f"помилка читання файлів ({exc.strerror or type(exc).__name__})"
    elif isinstance(exc, ValueError) and str(exc).startswith("Refusing"):
        text = "архів відхилено перевіркою безпеки (завеликий або з недопустимими шляхами)"
    else:
        text = f"помилка обробки ({type(exc).__name__})"
    return text + ", подробиці в журналі сервера"


def _unknown_eis(root: str, known: set[str]) -> list[str]:
    """Folders with archive files that look like EIC codes nobody here has.
    Blocking — run in a thread."""
    found = set()
    for where, dirs, files in os.walk(root):
        name = os.path.basename(where)
        if name in known:
            dirs[:] = []
            continue
        if files and _EIS_LIKE.match(name):
            found.add(name)
    return sorted(found)


class _Outcome:
    """Per-LUMG state in `progress`, and the reasons beside it (under
    update_job_lock.ERRORS_KEY). An error stays: a LUMG fed by two paths is
    not "done" because the second one went well."""

    def __init__(self, progress: dict | None):
        self.progress = progress if progress is not None else {}
        self.failed: set[int] = set()

    def set(self, lumg_id: int, state: str) -> None:
        if lumg_id not in self.failed:
            self.progress[lumg_id] = state

    def fail(self, lumg_id: int, text: str) -> None:
        self.failed.add(lumg_id)
        self.progress[lumg_id] = "error"
        self.note(lumg_id, text)

    def note(self, lumg_id: int, text: str) -> None:
        said = self.progress.setdefault(ERRORS_KEY, {})
        have = said.get(str(lumg_id))
        if have is None:
            said[str(lumg_id)] = text
        elif text not in have:
            said[str(lumg_id)] = f"{have} {text}"


def _broken_text(broken: list[str]) -> str:
    return (f"Не вдалося прочитати архіви ({len(broken)}): "
            f"{_names(os.path.basename(b) for b in broken)}.")


async def update_hostlibs(
    session: AsyncSession, lumg_id: int | None = None, progress: dict | None = None,
    archives_by_path: dict[str, list[str]] | None = None,
) -> set[str]:
    """Ingest every active LUMG path. Returns the paths whose group FAILED —
    per-path errors are contained (one bad archive must not sink the rest), so
    the caller needs them explicitly to decide what to retry.

    `archives_by_path` names the archives to read on each path — what the
    poller has not read before. Left out, every archive on the path is read,
    which is what an update asked for by hand means: it is asked for because
    something has to be read again — an EIC code that was added after the
    files arrived, an archive cleared, a reading rule corrected — and the log
    of what was read must not stand in the way of that.

    Why a LUMG was not read, or was read with something left out, goes into
    `progress` beside its state (see _Outcome); a run that read everything it
    was given says nothing there.
    """
    _cleanup_orphan_temp_dirs()
    failed_paths: set[str] = set()
    query = select(LumgDataPath).where(LumgDataPath.active == True)
    if lumg_id is not None:
        query = query.where(LumgDataPath.lumg_id == lumg_id)
    result = await session.execute(query)
    lumg_paths = result.scalars().all()

    if not lumg_paths:
        logger.warning("No active LumgDataPath found in DB — skipping hostlib update")
        raise NoActivePath(
            "Немає увімкненого шляху до архівів, тому оновлювати нічого. Увімкніть його: "
            "Адміністрування → Мережа → «Шляхи до даних».")

    outcome = _Outcome(progress)
    for lp in lumg_paths:
        outcome.set(lp.lumg_id, "pending")

    chunk_size = backend_settings.get("CHUNK_SIZE")

    # Load all EIS code → lumg_id mappings once
    eis_result = await session.execute(select(LumgEisCode))
    eis_to_lumg: dict[str, int] = {e.eis_code: e.lumg_id for e in eis_result.scalars().all()}

    def _find_eis_dirs(base_path: str) -> list[tuple[str, int]]:
        """Walk subdirs recursively, return (abs_path, lumg_id) for EIS-mapped folders."""
        results = []
        for root, dirs, _ in os.walk(base_path):
            for d in dirs:
                if d in eis_to_lumg:
                    results.append((os.path.join(root, d), eis_to_lumg[d]))
        return results

    _sem = asyncio.Semaphore(6)

    async def _process_lumg_direct(lumg_path, temp_path: str, quiet: bool):
        """Mode 2: write all files from temp_path directly into this LUMG (no EIS routing)."""
        outcome.set(lumg_path.lumg_id, "queued")
        async with _sem:
            outcome.set(lumg_path.lumg_id, "running")
            try:
                read = await _run_all_engines_parallel(temp_path, lumg_path.lumg_id, chunk_size)
            except Exception as e:
                logger.error(f"Error updating lumg_id={lumg_path.lumg_id}: {e}", exc_info=True)
                outcome.fail(lumg_path.lumg_id, f"Помилка під час запису: {failure_reason(e)}.")
                return
            if read == 0 and not quiet:
                outcome.fail(lumg_path.lumg_id, "В архівах немає даних, які можна прочитати.")
            else:
                outcome.set(lumg_path.lumg_id, "done")

    async def _process_path_group(path: str, lumg_path_list: list):
        """Unzip once, find EIS dirs once, route data correctly."""
        owners = [lp.lumg_id for lp in lumg_path_list]
        shown = shown_path(lumg_path_list[0].path, path)
        archives = archives_by_path.get(path) if archives_by_path else None
        # Everything on the path is read; a poller's run is given what is new.
        full = archives is None
        try:
            if full:
                why, archives = await asyncio.wait_for(
                    asyncio.to_thread(look_at, path), LOOK_SECONDS)
                if why is None and not archives:
                    why = "empty"
            else:
                exists = await asyncio.wait_for(
                    asyncio.to_thread(os.path.exists, path), LOOK_SECONDS)
                why = None if exists else "missing"
        except asyncio.TimeoutError:
            why = "silent"
        if why is not None:
            logger.error(f"Hostlib path {path!r}: {why} - skipping {len(owners)} LUMGs")
            if why != "empty":
                failed_paths.add(path)
            for lid in owners:
                outcome.fail(lid, path_problem(why, shown))
            return
        try:
            async with UnzipUtils(path, archives) as unzip_utils:
                logger.info(f"Unzipped {path!r} -> {unzip_utils.temp_path} "
                            f"({len(archives)} архівів, shared by {len(owners)} LUMGs)")
                broken = list(unzip_utils.broken)
                if broken:
                    for lid in owners:
                        outcome.note(lid, _broken_text(broken))
                # Nothing read and nothing to blame is worth a word only when
                # everything was asked for; a poller's new archive may well
                # hold another LUMG's folder alone.
                quiet = not full and not broken
                eis_dirs = _find_eis_dirs(unzip_utils.temp_path)
                unknown = await asyncio.to_thread(
                    _unknown_eis, unzip_utils.temp_path,
                    {os.path.basename(p) for p, _ in eis_dirs})
                if unknown:
                    logger.warning(f"{path!r}: folders with unknown EIC codes: {unknown[:20]}")
                if eis_dirs:
                    # Mode 1: EIS routing — discover dirs ONCE for the whole path group,
                    # then process each dir exactly once. Previously each LUMG called
                    # _find_eis_dirs independently, causing N×M redundant writes.
                    # When a single LUMG was requested, process ONLY its own EIS-coded
                    # devices: other LUMGs may share this folder and must not be touched.
                    if lumg_id is not None:
                        eis_dirs = [(p, lid) for p, lid in eis_dirs if lid == lumg_id]
                    targeted_ids = {lid for _, lid in eis_dirs}
                    for lid in owners:
                        if lid in targeted_ids:
                            continue
                        if quiet:
                            outcome.set(lid, "done")
                        else:
                            outcome.fail(lid, "В архівах немає папок з кодами ЄІС цього ЛУМГ"
                                         + (f"; є папки з невідомими кодами: {_names(unknown)}."
                                            if unknown else "."))
                    async with _sem:
                        for lid in targeted_ids:
                            outcome.set(lid, "running")
                        read: dict[int, int] = defaultdict(int)
                        # Folder by folder, and a folder that fails does not
                        # stop the rest: the path counts as failed either way.
                        for eis_path, resolved_lumg_id in eis_dirs:
                            try:
                                read[resolved_lumg_id] += await _run_all_engines_parallel(
                                    eis_path, resolved_lumg_id, chunk_size)
                            except Exception as e:
                                logger.error(f"EIS routing error for {eis_path!r}: {e}",
                                             exc_info=True)
                                failed_paths.add(path)
                                outcome.fail(resolved_lumg_id, (
                                    f"Папка {os.path.basename(eis_path)}: "
                                    f"{failure_reason(e)}."))
                        for lid in targeted_ids:
                            if read[lid] == 0 and not quiet:
                                outcome.fail(lid, "У папках з кодами ЄІС цього ЛУМГ немає "
                                             "даних, які можна прочитати.")
                            else:
                                outcome.set(lid, "done")
                    if unknown:
                        for lid in owners:
                            if lid not in outcome.failed:
                                outcome.note(lid, "Не прочитано папки з кодами ЄІС, яких "
                                             f"немає на цьому сервері: {_names(unknown)}.")
                else:
                    # Mode 2: direct — each LUMG in this path group gets all files.
                    if unknown:
                        for lid in owners:
                            outcome.note(lid, (
                                f"В архівах є папки з кодами ЄІС ({_names(unknown)}), але "
                                "жоден із них не заданий на цьому сервері, тож усе прочитано "
                                "в цей ЛУМГ без поділу за кодами."))
                    await asyncio.gather(*[
                        _process_lumg_direct(lp, unzip_utils.temp_path, quiet)
                        for lp in lumg_path_list
                    ])
        except Exception as e:
            logger.error(f"Error processing path {path!r}: {e}", exc_info=True)
            failed_paths.add(path)
            for lid in owners:
                if outcome.progress.get(lid) not in ("done", "error"):
                    outcome.fail(lid, f"Помилка під час читання {shown}: {failure_reason(e)}.")

    # ── Group LUMGs by path — unzip each unique path only once ─────────────────
    path_groups: dict[str, list] = defaultdict(list)
    for lp in lumg_paths:
        path_groups[str(resolve_stored_path(lp.path))].append(lp)

    logger.info(
        f"Starting update: {len(lumg_paths)} LUMGs across {len(path_groups)} unique path(s)"
    )

    await asyncio.gather(*[
        _process_path_group(path, lumg_list)
        for path, lumg_list in path_groups.items()
    ])
    return failed_paths


async def update_direct(path: str, lumg_id: int, session: AsyncSession, progress: dict | None = None):
    """Mode 2 forced: read all files from path directly into lumg_id, ignoring EIS codes."""
    outcome = _Outcome(progress)
    outcome.set(lumg_id, "running")

    chunk_size = backend_settings.get("CHUNK_SIZE")
    stored, path = path, str(resolve_stored_path(path))
    shown = shown_path(stored, path)

    try:
        why, archives = await asyncio.wait_for(asyncio.to_thread(look_at, path), LOOK_SECONDS)
        if why is None and not archives:
            why = "empty"
    except asyncio.TimeoutError:
        why = "silent"
    if why is not None:
        logger.error(f"Direct update path {path!r}: {why}")
        outcome.fail(lumg_id, path_problem(why, shown))
        return

    try:
        async with UnzipUtils(path, archives) as unzip_utils:
            if unzip_utils.broken:
                outcome.note(lumg_id, _broken_text(unzip_utils.broken))
            read = await _run_all_engines_parallel(unzip_utils.temp_path, lumg_id, chunk_size)
        if read == 0:
            outcome.fail(lumg_id, "В архівах немає даних, які можна прочитати.")
        else:
            outcome.set(lumg_id, "done")
    except Exception as e:
        logger.error(f"Error in direct update lumg_id={lumg_id}: {e}", exc_info=True)
        outcome.fail(lumg_id, f"Помилка під час читання {shown}: {failure_reason(e)}.")


if __name__ == "__main__":

    async def update():
        async with async_session_factory() as session:
            await update_hostlibs(session=session)

    asyncio.run(update())
