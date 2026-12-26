"""What may be deleted without losing or hiding an archive.

Where each archive hangs:

  * a physical line's and a DPD line's: on the line itself. Its corrector
    history can change without touching a row, and deleting the line would
    take everything.
  * an enterprise's: on the corrector (`dpd_device`). A history entry is only
    the window through which the point shows a slice of it. Removing the entry
    deletes nothing, but the slice may then be shown nowhere.
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import SQLModel, select

from backend.db.models.enterprise_model import EnterpriseDevice
from backend.services import device_history
from backend.services.config_transfer.bundle import scalars
from backend.settings import backend_settings

#: Rows that are part of their parent and go with it. A reference from any
#: other table, one added later included, keeps the row. That somebody follows
#: the alarms of a ЛУМГ or a line is no reason to keep it either: the choice
#: goes with the cascade, the user's other choices stay.
OWN_PARTS = {
    "lumg": {"lumg_data_path", "lumg_eis_code", "notify_user_scope"},
    "gas_volume_line": {"notify_user_scope"},
    "dpd_line": {"dpd_line_device", "dpd_line_job"},
    "virtual_line": {"virtual_line_member"},
    "gas_route": {"gas_route_member"},
    "enterprise": {"enterprise_device"},
}


#: The same, where the reference has no foreign key: a line of any kind is named
#: by its kind and id. {our table: line_kind}
LINE_KINDS = {"gas_volume_line": "physical", "virtual_line": "virtual", "dpd_line": "dpd"}
LINE_KIND_TABLES = ("weather_point_line", "grs_model_station_line")


class RowsBusy(RuntimeError):
    """A loader did not let go of the rows in time."""


async def take(session: AsyncSession, rows: dict[str, set[int]], seconds: float) -> None:
    """Lock all of these rows, {table: ids}, waiting `seconds` at most in all.

    A loader locks the lines it writes to in the order of its files, which no
    order of ours can follow. So nothing is held while waiting: as long as one
    row is busy the rest are let go, and only that one is waited for. Then
    nobody can be waiting for us, and there is no deadlock. Called before the
    first write, for the rows whose keys change or that may be removed.
    """
    end = time.monotonic() + seconds
    await session.execute(text("SAVEPOINT row_locks"))
    while (busy := await _first_busy(session, rows)) is not None:
        await session.execute(text("ROLLBACK TO SAVEPOINT row_locks"))
        left = int((end - time.monotonic()) * 1000)
        if left <= 0:
            raise RowsBusy
        await session.execute(text(f"SET LOCAL lock_timeout = {left}"))
        column = SQLModel.metadata.tables[busy[0]].c.id
        if (await session.execute(
            select(column).where(column == busy[1]).with_for_update()
        )).first() is None:
            rows[busy[0]].discard(busy[1])          # removed meanwhile
        await session.execute(text("ROLLBACK TO SAVEPOINT row_locks"))
    await session.execute(text("RELEASE SAVEPOINT row_locks"))


async def _first_busy(
    session: AsyncSession, rows: dict[str, set[int]]
) -> Optional[tuple[str, int]]:
    for table, ids in rows.items():
        column = SQLModel.metadata.tables[table].c.id
        got = set((await session.execute(
            select(column).where(column.in_(ids)).with_for_update(skip_locked=True)
        )).scalars())
        if len(got) < len(ids):
            return table, min(ids - got)
    return None


async def lock(session: AsyncSession, table: str, ids: Iterable[int]) -> None:
    """Hold the rows until the transaction ends.

    Inserting a row that refers to one of them needs a lock on it too. So a
    loader in the middle of its transaction is waited for, and what it stored
    is seen by the search that follows; one that comes later waits for us.
    Without this its rows would go with the cascade."""
    column = SQLModel.metadata.tables[table].c.id
    await session.execute(
        select(column).where(column.in_(list(ids))).order_by(column).with_for_update())


async def in_use(session: AsyncSession, table: str, ids: Iterable[int]) -> set[int]:
    """Those of `ids` that something other than their own parts refers to.
    Locks them first, so the answer holds until the transaction ends."""
    ids, used = list(ids), set()
    if not ids:
        return used
    await lock(session, table, ids)
    for name in LINE_KIND_TABLES if table in LINE_KINDS else ():
        soft = SQLModel.metadata.tables[name].c
        used.update((await session.execute(select(soft.line_id).where(
            soft.line_kind == LINE_KINDS[table], soft.line_id.in_(ids)))).scalars())
    for other in SQLModel.metadata.tables.values():
        if other.name in OWN_PARTS.get(table, ()):
            continue
        for key in other.foreign_keys:
            if key.column.table.name == table:
                rows = await session.execute(
                    select(key.parent).where(key.parent.in_(ids)).distinct())
                used.update(rows.scalars())
    return used


@dataclass(frozen=True)
class Span:
    """The window a history entry had before the import."""

    link_id: int
    enterprise_id: int
    device_id: int
    since: datetime
    until: Optional[datetime]


def spans_of(links: Iterable[EnterpriseDevice]) -> list[Span]:
    points: dict[int, list] = defaultdict(list)
    for link in links:
        points[link.enterprise_id].append(link)
    return [
        Span(link.id, link.enterprise_id, link.device_id, since, until)
        for entries in points.values()
        for link, since, until in device_history.resolve_windows(entries)
    ]


async def hidden(
    session: AsyncSession, spans: list[Span], without: set[int]
) -> list[Span]:
    """Spans holding archive rows that no window shows any more, once the
    history entries `without` are gone. Reads the database as it stands, so
    the rest of the changes have to be flushed."""
    devices = {s.device_id for s in spans}
    if not devices:
        return []
    await lock(session, "dpd_device", devices)
    points = select(EnterpriseDevice.enterprise_id).where(
        EnterpriseDevice.device_id.in_(devices))
    links = [link for link in await scalars(
        session, select(EnterpriseDevice).where(EnterpriseDevice.enterprise_id.in_(points))
    ) if link.id not in without]
    shown: dict[int, list[tuple]] = defaultdict(list)
    for span in spans_of(links):
        shown[span.device_id].append((span.since, span.until))

    out = []
    for span in spans:
        for since, until in _uncovered(span.since, span.until, shown[span.device_id]):
            if await _has_archive(session, span.device_id, since, until):
                out.append(span)
                break
    return out


def _uncovered(since: datetime, until: Optional[datetime], windows: list[tuple]) -> list[tuple]:
    end = until or datetime.max
    gaps, at = [], since
    for start, stop in sorted((w[0], w[1] or datetime.max) for w in windows):
        if stop <= at or start >= end:
            continue
        if start > at:
            gaps.append((at, start))
        at = max(at, stop)
    if at < end:
        gaps.append((at, end))
    return gaps


async def _has_archive(
    session: AsyncSession, device_id: int, since: datetime, until: datetime
) -> bool:
    """A daily row belongs to the window covering the start of its gas day
    (device_history.attribution_stamp)."""
    return bool((await session.execute(text(
        "SELECT EXISTS (SELECT 1 FROM dpd_hourly_archive WHERE device_id = :dev"
        "  AND stamp >= :since AND stamp < :until)"
        " OR EXISTS (SELECT 1 FROM dpd_daily_archive WHERE device_id = :dev"
        "  AND day + make_interval(hours => :hour) >= :since"
        "  AND day + make_interval(hours => :hour) < :until)"
    ), {"dev": device_id, "since": since, "until": until,
        "hour": int(backend_settings.get("CONTRACT_HOUR", 7))})).scalar())
