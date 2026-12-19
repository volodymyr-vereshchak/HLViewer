"""Walking the event tables page by page shows every event exactly once.

Events come in bursts: a calculator writes many of them with one timestamp, and
names and values repeat even more. Sorted by such a column alone the rows have
no defined order inside a tie, so LIMIT/OFFSET may return a row on two pages
and never return another.
"""
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import insert

from backend.db.dao.edit_archive_dao import EditArchiveDao
from backend.db.dao.sys_archive_dao import SysArchiveDao
from backend.db.engine import async_session_factory
from backend.db.models import EditArchive, GasVolumeCalc, SysArchive
from backend.db.models import EditType, GasVolumeCalcType, SysType

EVENTS = 260
PERIODS = 4
START = datetime(2026, 3, 1, 10)
# Event i has code i // PERIODS, so each (period, code) pair is unique while
# every timestamp is shared by 65 events. Only codes below NAMED_CODES have a
# dictionary entry; the others sort as NULL names, which is one more big tie.
NAMED_CODES = 40
NAMES = 2


def _order(i: int) -> int:
    """A fixed shuffle, so that insertion order is not already the sort order."""
    return i * 97 % EVENTS


@pytest_asyncio.fixture
async def events(seed_topology) -> int:
    line_id = seed_topology["line1"]
    async with async_session_factory() as session:
        calc_type = GasVolumeCalcType(type_id=7, type_name="Тест")
        session.add(calc_type)
        await session.flush()
        calc = await session.get(GasVolumeCalc, seed_topology["calc"])
        calc.type_id = calc_type.id

        for code in range(NAMED_CODES):
            name = f"Подія {code % NAMES}"
            session.add(SysType(
                sys_type_id=code, gas_volume_calc_type_id=7, sys_name=name))
            session.add(EditType(
                edit_type_id=code, gas_volume_calc_type_id=7, edit_name=name))

        shuffled = [_order(i) for i in range(EVENTS)]
        await session.execute(insert(SysArchive), [
            {
                "line_id": line_id,
                "period": START + timedelta(hours=i % PERIODS),
                "sys_type_id": i // PERIODS,
                "volume": float(i % 3),
            }
            for i in shuffled
        ])
        await session.execute(insert(EditArchive), [
            {
                "line_id": line_id,
                "period": START + timedelta(hours=i % PERIODS),
                "edit_type_id": i // PERIODS,
                "old_value": i % 3,
                "new_value": i % 2,
            }
            for i in shuffled
        ])
        await session.commit()
    return line_id


async def _walk(dao_cls, line_id, size, order_by, order_dir) -> list[dict]:
    """Every page in turn, each in its own session, as the HTTP requests are."""
    rows, skip = [], 0
    while True:
        async with async_session_factory() as session:
            page = await dao_cls(session).get_range_paged(
                line_id=[line_id], skip=skip, limit=size,
                order_by=order_by, order_dir=order_dir,
            )
        assert page["total"] == EVENTS
        rows += page["items"]
        skip += size
        if skip >= EVENTS:
            return rows


@pytest.mark.parametrize("size", [10, 50, 100])
@pytest.mark.parametrize("order_dir", ["asc", "desc"])
@pytest.mark.parametrize("dao_cls, order_by", [
    (dao, column)
    for dao in (SysArchiveDao, EditArchiveDao)
    for column in dao._ORDER_COLUMNS
])
async def test_pages_cover_every_event_once(
    events, dao_cls, order_by, order_dir, size
):
    rows = await _walk(dao_cls, events, size, order_by, order_dir)

    ids = [row["id"] for row in rows]
    assert len(ids) == EVENTS
    assert len(set(ids)) == EVENTS, "an event is on two pages, another on none"

    # Inside a tie the id decides, in the direction that was asked for. This
    # holds whatever plan Postgres picks, so it fails without the tie-breaker
    # even where the pages happen to line up.
    for prev, cur in zip(rows, rows[1:]):
        if prev[order_by] == cur[order_by]:
            assert (prev["id"] < cur["id"]) == (order_dir == "asc")


@pytest.mark.parametrize("dao_cls", [SysArchiveDao, EditArchiveDao])
@pytest.mark.parametrize("order_dir", ["asc", "desc"])
async def test_requested_column_still_leads(events, dao_cls, order_dir):
    rows = await _walk(dao_cls, events, 50, "period", order_dir)
    periods = [row["period"] for row in rows]
    assert periods == sorted(periods, reverse=order_dir == "desc")
