"""What an archive update asked for by hand is checked for before it starts.

The update runs in the background; whatever it cannot do it can only tell
afterwards, through /update_data/status. What is cheap to see up front — no
path switched on, an unknown LUMG, a folder that is not there — is answered at
once instead, so that "started" is never said for something that cannot run.
Nothing here holds the update lock.
"""
import asyncio

from sqlmodel import select

from backend.db.engine import async_session_factory
from backend.db.models.lumg_model import Lumg, LumgDataPath
from backend.hl_engine.main import look_at, path_problem, shown_path
from backend.utils.path_utils import resolve_stored_path

PATHS_SCREEN = "Адміністрування → Мережа → «Шляхи до даних»"
#: A request waits this long for a folder; the update itself waits longer.
LOOK_SECONDS = 10
_SHOW = 5


class UpdateRefused(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def _lumg(session, lumg_id: int) -> Lumg:
    lumg = await session.get(Lumg, lumg_id)
    if lumg is None:
        raise UpdateRefused(404, f"ЛУМГ з id {lumg_id} не знайдено.")
    return lumg


async def check_update(lumg_id: int | None = None) -> None:
    """Refused (409) when there is no active path to read."""
    async with async_session_factory() as session:
        if lumg_id is not None:
            lumg = await _lumg(session, lumg_id)
            path = (await session.execute(
                select(LumgDataPath).where(LumgDataPath.lumg_id == lumg_id)
            )).scalars().first()
            if path is None:
                raise UpdateRefused(409, (
                    f"Для ЛУМГ «{lumg.name}» не задано шлях до архівів, тому оновлювати "
                    f"нічого. Задайте й увімкніть його: {PATHS_SCREEN}."))
            if not path.active:
                raise UpdateRefused(409, (
                    f"Шлях до архівів ЛУМГ «{lumg.name}» вимкнено, тому оновлювати нічого. "
                    f"Увімкніть його: {PATHS_SCREEN}."))
            return
        rows = (await session.execute(
            select(Lumg.name, LumgDataPath.active)
            .join(LumgDataPath, LumgDataPath.lumg_id == Lumg.id)
            .order_by(Lumg.name)
        )).all()
    if any(active for _, active in rows):
        return
    off = [f"«{name}»" for name, _ in rows]
    detail = "Немає жодного увімкненого шляху до архівів, тому оновлювати нічого."
    if off:
        rest = len(off) - _SHOW
        detail += (f" Вимкнено шляхи ЛУМГ: {', '.join(off[:_SHOW])}"
                   + (f" та ще {rest}" if rest > 0 else "") + ".")
    raise UpdateRefused(409, f"{detail} Увімкніть потрібні: {PATHS_SCREEN}.")


async def check_direct(lumg_id: int, path: str) -> None:
    """Refused (404 for the LUMG, 400 for the folder) when the folder cannot
    be read or holds no archives."""
    async with async_session_factory() as session:
        await _lumg(session, lumg_id)
    if not path or not path.strip():
        raise UpdateRefused(400, "Вкажіть шлях до папки з архівами.")
    resolved = str(resolve_stored_path(path))
    try:
        why, archives = await asyncio.wait_for(
            asyncio.to_thread(look_at, resolved), LOOK_SECONDS)
    except asyncio.TimeoutError:
        why, archives = "silent", []
    if why is None and not archives:
        why = "empty"
    if why is not None:
        raise UpdateRefused(400, path_problem(why, shown_path(path, resolved)))
