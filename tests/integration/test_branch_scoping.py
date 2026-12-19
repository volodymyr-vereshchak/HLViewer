"""Branch scoping of the read endpoints: naming another branch's line, ring,
DPD line or enterprise must not read it.

`scoped_viewer_client` is limited to branch 1 of `seed_two_branches`;
`viewer_client` has no branch entries, which means no restriction.
"""

import io
from datetime import date, datetime

import openpyxl
import pandas as pd
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from backend.api.main import app
from backend.db.engine import async_session_factory
from backend.db.models import (
    DailyArchive, EditArchive, HourlyArchive, Param, SysArchive,
)
from backend.db.models.app_user_model import AppUserBranchAccess
from backend.db.models.dpd_line_model import DpdLine
from backend.db.models.enterprise_model import Enterprise
from backend.db.models.grmu_branch_model import (
    GrmuBranch, GrmuBranchDeviceMapping, VirtualLine, VirtualLineMember,
)
from backend.db.models.lumg_model import LumgEisCode
from tests.conftest import VIEWER_PASSWORD, VIEWER_USERNAME

RANGE = {"from_date": "2024-12-25T00:00:00", "to_date": "2024-12-25T23:59:59"}
DAYS = {"from_date": "2024-12-25", "to_date": "2024-12-25"}
KINDS = ["hourly", "daily", "sys", "edit", "param"]
_FLOATS = {n: 0.0 for n, f in Param.model_fields.items() if f.annotation is float}


def _record(kind: str, line_id: int, hour: int):
    at = datetime(2024, 12, 25, hour)
    numbers = dict(w_volume_dp=0.0, pressure=5.0, temperature=20.0, density=0.7)
    if kind == "hourly":
        return HourlyArchive(period=at, volume=10.0 * line_id, line_id=line_id, **numbers)
    if kind == "daily":
        # One row per day: the day differs so that the newest one is told apart.
        return DailyArchive(period=date(2024, 12, 25), volume=10.0 * line_id,
                            line_id=line_id, **numbers)
    if kind == "sys":
        return SysArchive(period=at, sys_type_id=1, volume=1.0, line_id=line_id)
    if kind == "edit":
        return EditArchive(period=at, old_value=1, new_value=2, edit_type_id=1,
                           line_id=line_id)
    return Param(**{**_FLOATS, "period": at, "line_id": line_id})


async def _add(*rows):
    async with async_session_factory() as session:
        for row in rows:
            session.add(row)
        await session.commit()


async def _ring(branch_id: int, name: str, *line_ids: int, dpd=()) -> int:
    async with async_session_factory() as session:
        ring = VirtualLine(name=name, branch_id=branch_id)
        session.add(ring)
        await session.flush()
        for line_id in line_ids:
            session.add(VirtualLineMember(virtual_line_id=ring.id, line_id=line_id))
        for dpd_id in dpd:
            session.add(VirtualLineMember(virtual_line_id=ring.id, dpd_line_id=dpd_id))
        await session.commit()
        return ring.id


@pytest_asyncio.fixture
async def world(seed_two_branches) -> dict:
    """Both branches filled alike. Ids are set apart by kind: the test schema
    is built from metadata, without the shared id sequence production has."""
    ids = dict(seed_two_branches)
    for n, hour in ((1, 3), (2, 9)):
        line = ids[f"line{n}"]
        await _add(*(_record(kind, line, hour) for kind in KINDS))
        ids[f"dpd{n}"] = 1000 + n
        await _add(DpdLine(id=1000 + n, name=f"ДПД {n}", branch_id=ids[f"branch{n}"]))
        await _add(Enterprise(id=n, enterprise_name=f"Підприємство {n}",
                              branch_id=ids[f"branch{n}"], line_id=line))
        await _add(LumgEisCode(lumg_id=ids[f"lumg{n}"], eis_code=f"EISCODE{n}"))
        await _add(GrmuBranchDeviceMapping(
            branch_id=ids[f"branch{n}"], line_id=line, ser_num=n, mf_dev=1,
            type_dev=1, ch_num=0))
    async with async_session_factory() as session:
        # Rings start well above the lines for the same reason.
        from sqlalchemy import text
        await session.execute(text("ALTER SEQUENCE virtual_line_id_seq RESTART WITH 5000"))
        await session.commit()
    ids["ring1"] = await _ring(ids["branch1"], "Кільце 1", ids["line1"])
    ids["ring2"] = await _ring(ids["branch2"], "Кільце 2", ids["line2"])
    ids["mixed"] = await _ring(ids["branch1"], "Мішане", ids["line1"], ids["line2"])
    ids["mixed_dpd"] = await _ring(ids["branch1"], "Мішане ДПД", ids["line1"],
                                   dpd=(ids["dpd2"],))
    ids["foreign_owner"] = await _ring(ids["branch2"], "Чуже з моєю лінією", ids["line1"])
    return ids


@pytest_asyncio.fixture
async def empty_viewer_client(seed_users, world):
    """A viewer whose only branch has no lines at all."""
    async with async_session_factory() as session:
        branch = GrmuBranch(name="Порожня філія")
        session.add(branch)
        await session.flush()
        session.add(AppUserBranchAccess(user_id=seed_users["viewer"], branch_id=branch.id))
        await session.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post("/auth/login", json={
            "username": VIEWER_USERNAME, "password": VIEWER_PASSWORD})
        assert resp.status_code == 200
        yield client


async def _get(client, path, **params):
    resp = await client.get(path, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _status(client, path) -> int:
    return (await client.get(path)).status_code


@pytest.mark.parametrize("kind", KINDS)
class TestCounts:
    async def _count(self, client, kind, **params) -> int:
        rows = await _get(client, f"/{kind}_counts/", **RANGE, **params)
        return sum(row["record_count"] for row in rows)

    async def test_unrestricted(self, viewer_client, world, kind):
        assert await self._count(viewer_client, kind) == 2
        assert await self._count(viewer_client, kind, line_id=[world["line2"]]) == 1

    async def test_restricted(self, scoped_viewer_client, world, kind):
        own, foreign = world["line1"], world["line2"]
        assert await self._count(scoped_viewer_client, kind, line_id=[own]) == 1
        assert await self._count(scoped_viewer_client, kind, line_id=[foreign]) == 0
        assert await self._count(scoped_viewer_client, kind, line_id=[own, foreign]) == 1
        assert await self._count(scoped_viewer_client, kind) == 1

    async def test_no_permitted_lines(self, empty_viewer_client, world, kind):
        assert await self._count(empty_viewer_client, kind) == 0
        assert await self._count(empty_viewer_client, kind, line_id=[world["line1"]]) == 0


@pytest.mark.parametrize("kind", KINDS)
class TestLastPeriod:
    async def _last(self, client, kind, **params):
        return (await _get(client, f"/{kind}_last_period/", **params))["last_period"]

    async def _move_foreign(self, world, kind):
        """The daily rows share a day; give the foreign branch a newer one."""
        if kind == "daily":
            await _add(DailyArchive(
                period=date(2024, 12, 26), volume=1.0, w_volume_dp=0.0, pressure=5.0,
                temperature=20.0, density=0.7, line_id=world["line2"]))
            return "2024-12-25", "2024-12-26"
        return "2024-12-25T03:00:00", "2024-12-25T09:00:00"

    async def test_unrestricted(self, viewer_client, world, kind):
        own, foreign = await self._move_foreign(world, kind)
        assert await self._last(viewer_client, kind) == foreign
        assert await self._last(viewer_client, kind, line_id=[world["line1"]]) == own

    async def test_restricted(self, scoped_viewer_client, world, kind):
        own, _ = await self._move_foreign(world, kind)
        line1, line2 = world["line1"], world["line2"]
        assert await self._last(scoped_viewer_client, kind) == own
        assert await self._last(scoped_viewer_client, kind, line_id=[line1]) == own
        assert await self._last(scoped_viewer_client, kind, line_id=[line1, line2]) == own
        assert await self._last(scoped_viewer_client, kind, line_id=[line2]) is None

    async def test_no_permitted_lines(self, empty_viewer_client, world, kind):
        assert await self._last(empty_viewer_client, kind) is None
        assert await self._last(empty_viewer_client, kind, line_id=[world["line1"]]) is None


@pytest.mark.parametrize("path", ["/hourly_virtual/", "/daily_virtual/"])
class TestVirtualArchive:
    async def _lines(self, client, path, *line_ids) -> set:
        params = {"line_id": list(line_ids)} if line_ids else {}
        return {row["line_id"] for row in await _get(client, path, **RANGE, **params)}

    async def test_unrestricted(self, viewer_client, world, path):
        w = world
        assert await self._lines(viewer_client, path) == {w["line1"], w["line2"]}
        assert await self._lines(
            viewer_client, path, w["ring1"], w["ring2"], w["mixed"], w["line2"]
        ) == {w["ring1"], w["ring2"], w["mixed"], w["line2"]}

    async def test_restricted(self, scoped_viewer_client, world, path):
        w = world
        client = scoped_viewer_client
        assert await self._lines(client, path, w["ring1"]) == {w["ring1"]}
        assert await self._lines(client, path, w["ring2"]) == set()
        assert await self._lines(client, path, w["line2"]) == set()
        assert await self._lines(client, path, w["line1"], w["line2"], w["ring1"],
                                 w["ring2"]) == {w["line1"], w["ring1"]}
        # Without ids: the permitted physical lines, never the whole table.
        assert await self._lines(client, path) == {w["line1"]}

    async def test_ring_reaching_into_another_branch_is_dropped(
        self, scoped_viewer_client, world, path
    ):
        for ring in ("mixed", "mixed_dpd", "foreign_owner"):
            assert await self._lines(scoped_viewer_client, path, world[ring]) == set()

    async def test_no_permitted_lines(self, empty_viewer_client, world, path):
        assert await self._lines(empty_viewer_client, path) == set()
        assert await self._lines(
            empty_viewer_client, path, world["line1"], world["ring1"]) == set()

    async def test_ring_without_members_is_empty(self, viewer_client, world, path):
        ring = await _ring(world["branch1"], "Без ліній")
        assert await self._lines(viewer_client, path, ring) == set()


async def test_virtual_archive_scopes_dpd_lines(
    scoped_viewer_client, admin_client, world
):
    from sqlalchemy import text
    async with async_session_factory() as session:
        for n in (1, 2):
            await session.execute(text(
                "INSERT INTO dpd_line_hourly_archive (dpd_line_id, stamp, volume) "
                "VALUES (:id, '2024-12-25 05:00', 7)"), {"id": world[f"dpd{n}"]})
        await session.commit()
    ask = {**RANGE, "line_id": [world["dpd1"], world["dpd2"]]}
    everything = await _get(admin_client, "/hourly_virtual/", **ask)
    assert {r["line_id"] for r in everything} == {world["dpd1"], world["dpd2"]}
    scoped = await _get(scoped_viewer_client, "/hourly_virtual/", **ask)
    assert {r["line_id"] for r in scoped} == {world["dpd1"]}


class TestRingLists:
    async def test_unrestricted(self, viewer_client, world):
        rings = {world[k] for k in ("ring1", "ring2", "mixed", "mixed_dpd", "foreign_owner")}
        assert {r["id"] for r in await _get(viewer_client, "/virtual_lines/")} == rings
        visible = await _get(viewer_client, "/virtual_lines/visible")
        assert {r["id"] for r in visible} == rings

    async def test_restricted(self, scoped_viewer_client, world):
        listed = await _get(scoped_viewer_client, "/virtual_lines/")
        assert [r["id"] for r in listed] == [world["ring1"]]
        assert await _get(scoped_viewer_client, "/virtual_lines/",
                          branch_id=world["branch2"]) == []
        visible = await _get(scoped_viewer_client, "/virtual_lines/visible")
        assert [r["id"] for r in visible] == [world["ring1"]]

    async def test_line_does_not_vanish_into_a_hidden_ring(self, admin_client,
                                                           scoped_viewer_client, world):
        assert (await admin_client.delete(f"/virtual_lines/{world['ring1']}")).status_code == 204
        visible = await _get(scoped_viewer_client, "/virtual_lines/visible")
        assert [(r["id"], r["is_virtual"]) for r in visible] == [(world["line1"], False)]

    async def test_no_permitted_lines(self, empty_viewer_client, world):
        assert await _get(empty_viewer_client, "/virtual_lines/") == []
        assert await _get(empty_viewer_client, "/virtual_lines/visible") == []


class TestByIdReads:
    """Another branch's object answers exactly like one that does not exist."""

    @pytest.mark.parametrize("path", [
        "/lines/{line}", "/lines/{line}/archive/preview",
        "/dpd_lines/{dpd}/init/status", "/dpd_lines/{dpd}/archive/preview",
        "/enterprise/{n}/archive/preview", "/enterprise-mappings/{n}/phone-from-dpd",
        "/grmu_branch/{branch}",
    ])
    async def test_404_for_another_branch(
        self, admin_client, scoped_viewer_client, world, path
    ):
        def of(n):
            return path.format(n=n, line=world[f"line{n}"], dpd=world[f"dpd{n}"],
                               branch=world[f"branch{n}"])
        assert await _status(admin_client, of(2)) == 200
        assert await _status(scoped_viewer_client, of(1)) == 200
        assert await _status(scoped_viewer_client, of(2)) == 404

    async def test_unrestricted_viewer(self, viewer_client, world):
        assert await _status(viewer_client, f"/lines/{world['line2']}") == 200
        assert await _status(viewer_client, "/enterprise/2/archive/preview") == 200

    async def test_no_permitted_lines(self, empty_viewer_client, world):
        assert await _status(empty_viewer_client, f"/lines/{world['line1']}") == 404
        assert await _status(empty_viewer_client, "/enterprise/1/archive/preview") == 404

    async def test_eis_codes(self, admin_client, scoped_viewer_client, world):
        own, foreign = (f"/lumgs/{world[f'lumg{n}']}/eis-codes" for n in (1, 2))
        assert len(await _get(admin_client, foreign)) == 1
        assert len(await _get(scoped_viewer_client, own)) == 1
        assert await _get(scoped_viewer_client, foreign) == []

    async def test_device_mappings(self, admin_client, scoped_viewer_client, world):
        everything = "/grmu_branch/device-mappings/all"
        own, foreign = (f"/grmu_branch/{world[f'branch{n}']}/device-mappings" for n in (1, 2))
        assert len(await _get(admin_client, everything)) == 2
        assert [r["ser_num"] for r in await _get(scoped_viewer_client, everything)] == [1]
        assert await _get(scoped_viewer_client, everything, branch_id=world["branch2"]) == []
        assert len(await _get(scoped_viewer_client, own)) == 1
        assert await _get(scoped_viewer_client, foreign) == []


def _assignment(n: int, line_id: int, branch_id: int) -> dict:
    return {
        "enterprise_id": n, "assignment_id": n, "device_id": n, "line_id": line_id,
        "branch_id": branch_id, "serNum": n, "mfDev": 1, "typeDev": 1, "chNum": 0,
        "enterprise_name": f"Підприємство {n}", "win_from": datetime(1970, 1, 1),
        "win_to": None,
    }


class TestEnterpriseVolumes:
    """What reaches the volume reader is what decides what is returned, so the
    resolved correctors are captured there."""

    @pytest_asyncio.fixture
    async def asked(self, mocker, world):
        by_line = {world[f"line{n}"]: _assignment(n, world[f"line{n}"], world[f"branch{n}"])
                   for n in (1, 2)}

        async def for_lines(line_ids, session, **_):
            return [by_line[lid] for lid in line_ids if lid in by_line]

        async def for_one(key, session, **_):
            return [a for a in by_line.values() if a["enterprise_id"] == key]

        async def for_codes(ser, mf, kind, ch, session, **_):
            return [a for a in by_line.values() if a["serNum"] == ser]

        ep = "backend.api.endpoints.enterprise_ep."
        virtual = "backend.api.endpoints.enterprise_virtual_ep."
        mocker.patch(ep + "get_devices_for_lines_db", for_lines)
        mocker.patch(virtual + "get_devices_for_lines_db", for_lines)
        mocker.patch(ep + "get_assignments_for_enterprise_db", for_one)
        mocker.patch(ep + "get_assignments_for_device_id_db", for_one)
        mocker.patch(ep + "get_assignments_for_device_db", for_codes)
        seen = set()

        async def fetch(devices, *_, **__):
            seen.update(d["enterprise_id"] for d in devices)
            return []

        mocker.patch(ep + "fetch_dpd_volumes", fetch)
        mocker.patch(virtual + "fetch_dpd_volumes", fetch)

        async def ask(client, path, **params) -> set:
            seen.clear()
            resp = await client.get(path, params={**DAYS, **params})
            assert resp.status_code == 200, resp.text
            return set(seen)

        return ask

    @pytest.mark.parametrize("path", ["/enterprise/volumes/", "/enterprise/volumes/stream"])
    async def test_by_line_point_and_device(
        self, asked, admin_client, scoped_viewer_client, world, path
    ):
        both = [world["line1"], world["line2"]]
        assert await asked(admin_client, path, line_id=both) == {1, 2}
        assert await asked(scoped_viewer_client, path, line_id=both) == {1}
        assert await asked(scoped_viewer_client, path, line_id=[world["line2"]]) == set()
        for key in ("enterprise_id", "deviceId"):
            assert await asked(admin_client, path, **{key: 2}) == {2}
            assert await asked(scoped_viewer_client, path, **{key: 1}) == {1}
            assert await asked(scoped_viewer_client, path, **{key: 2}) == set()
        codes = {"mfDev": 1, "typeDev": 1, "chNum": 0}
        assert await asked(admin_client, path, serNum=2, **codes) == {2}
        assert await asked(scoped_viewer_client, path, serNum=2, **codes) == set()
        # A refused line must not fall through to the lookup by device codes.
        assert await asked(scoped_viewer_client, path, line_id=[world["line2"]],
                           serNum=1, **codes) == set()

    @pytest.mark.parametrize("path, extra", [
        ("/enterprise/volumes_virtual/", {}),
        ("/enterprise/volumes/stream", {"virtual": "true"}),
    ])
    async def test_rings(self, asked, admin_client, scoped_viewer_client, world, path, extra):
        rings = [world["ring1"], world["ring2"]]
        assert await asked(admin_client, path, line_id=rings, **extra) == {1, 2}
        assert await asked(scoped_viewer_client, path, line_id=rings, **extra) == {1}
        for ring in ("ring2", "mixed", "foreign_owner"):
            assert await asked(scoped_viewer_client, path,
                               line_id=[world[ring]], **extra) == set()

    async def test_unrestricted_viewer(self, asked, viewer_client, world):
        assert await asked(viewer_client, "/enterprise/volumes/",
                           line_id=[world["line1"], world["line2"]]) == {1, 2}

    async def test_no_permitted_lines(self, asked, empty_viewer_client, world):
        for path in ("/enterprise/volumes/", "/enterprise/volumes_virtual/",
                     "/enterprise/volumes/stream"):
            assert await asked(empty_viewer_client, path, line_id=[world["line1"]]) == set()


class TestEnterpriseFiles:
    async def _names(self, client) -> tuple[set, set]:
        resp = await client.get("/enterprise-mappings/export")
        assert resp.status_code == 200
        wb = openpyxl.load_workbook(io.BytesIO(resp.content))
        points = {r[0] for r in wb["Дані"].iter_rows(min_row=3, max_col=1, values_only=True)}
        lines = {r[0] for r in wb["Довідник"].iter_rows(
            min_row=2, min_col=4, max_col=4, values_only=True)}
        return points - {None}, lines - {None}

    async def test_export(self, admin_client, scoped_viewer_client, world):
        w = world
        assert await self._names(admin_client) == (
            {"Підприємство 1", "Підприємство 2"},
            {w["line1"], w["line2"], w["dpd1"], w["dpd2"]})
        assert await self._names(scoped_viewer_client) == (
            {"Підприємство 1"}, {w["line1"], w["dpd1"]})

    async def test_nothing_permitted(self, empty_viewer_client, world):
        assert await self._names(empty_viewer_client) == (set(), set())

    async def test_template_lists_permitted_lines(self, scoped_viewer_client, world):
        resp = await scoped_viewer_client.get("/enterprise-mappings/template")
        ref = openpyxl.load_workbook(io.BytesIO(resp.content))["Довідник"]
        lines = {r[0] for r in ref.iter_rows(min_row=2, min_col=4, max_col=4, values_only=True)}
        assert lines - {None} == {world["line1"], world["dpd1"]}

    async def test_legacy_excel_list(self, admin_client, scoped_viewer_client, world, mocker):
        rows = [{"line_id": line, "serNum": i, "mfDev": 1, "typeDev": 1, "chNum": 0,
                 "enterprise_name": f"П{i}", "active": True, "enabled": True}
                for i, line in enumerate((world["line1"], world["line2"], None), 1)]
        mocker.patch("backend.api.endpoints.enterprise_ep.load_mappings",
                     return_value=pd.DataFrame(rows))
        assert len(await _get(admin_client, "/enterprise/mappings/")) == 3
        scoped = await _get(scoped_viewer_client, "/enterprise/mappings/")
        assert [r["enterprise_name"] for r in scoped] == ["П1"]


class TestHourlyCompact:
    async def _lines(self, client, *line_ids) -> set:
        body = await _get(client, "/hourly_compact/", **RANGE, line_id=list(line_ids))
        return {row[0] for row in body["rows"]}

    async def test_unrestricted(self, viewer_client, world):
        ids = [world[k] for k in ("line2", "ring1", "ring2", "mixed", "foreign_owner")]
        assert await self._lines(viewer_client, *ids) == set(ids)

    async def test_restricted(self, scoped_viewer_client, world):
        w = world
        assert await self._lines(scoped_viewer_client, w["line1"], w["line2"],
                                 w["ring1"], w["ring2"]) == {w["line1"], w["ring1"]}
        for ring in ("mixed", "mixed_dpd", "foreign_owner"):
            assert await self._lines(scoped_viewer_client, w[ring]) == set(), ring

    async def test_no_permitted_lines(self, empty_viewer_client, world):
        assert await self._lines(empty_viewer_client, world["line1"], world["ring1"]) == set()

    @staticmethod
    async def _dpd_ring(world) -> int:
        """Rows for both DPD lines, and a ring of branch 1 with nothing but
        its DPD line, so that a row of the ring can only come from there."""
        from sqlalchemy import text
        async with async_session_factory() as session:
            for n in (1, 2):
                await session.execute(text(
                    "INSERT INTO dpd_line_hourly_archive (dpd_line_id, stamp, volume) "
                    "VALUES (:id, '2024-12-25 05:00', 7)"), {"id": world[f"dpd{n}"]})
            await session.commit()
        return await _ring(world["branch1"], "Кільце з ДПД", dpd=(world["dpd1"],))

    async def test_dpd_line_and_ring(self, admin_client, scoped_viewer_client, world):
        ring = await self._dpd_ring(world)
        own, foreign = world["dpd1"], world["dpd2"]
        assert await self._lines(admin_client, own, foreign, ring) == {own, foreign, ring}
        assert await self._lines(scoped_viewer_client, own, foreign) == {own}
        assert await self._lines(scoped_viewer_client, foreign) == set()
        assert await self._lines(scoped_viewer_client, ring) == {ring}

    async def test_dpd_line_and_ring_no_permitted_lines(self, empty_viewer_client, world):
        ring = await self._dpd_ring(world)
        assert await self._lines(empty_viewer_client, world["dpd1"], ring) == set()


async def test_ring_validation_is_admin_only(
    admin_client, viewer_client, scoped_viewer_client, world
):
    path = "/virtual_lines/validate"
    assert await _status(admin_client, path) == 200
    assert await _status(viewer_client, path) == 403
    assert await _status(scoped_viewer_client, path) == 403


async def test_no_lines_resolve_to_no_devices(world):
    """The volume tests above replace this lookup; here it is the real one.
    A scope that leaves no lines passes it an empty list."""
    from backend.db.dao.enterprise_dao import EnterpriseDao
    from backend.db.models.enterprise_model import EnterpriseDevice
    from backend.services.enterprise_mappings import get_devices_for_lines_db

    async with async_session_factory() as session:
        device = await EnterpriseDao(session).get_or_create_device(
            777, None, 0, mf_dev=1, type_dev=1)
        session.add(EnterpriseDevice(
            enterprise_id=1, device_id=device.id, installed_from=datetime(2020, 1, 1)))
        await session.commit()
        for kwargs in ({}, {"addressable_only": False, "include_inactive": True}):
            found = await get_devices_for_lines_db([world["line1"]], session, **kwargs)
            assert [d["serNum"] for d in found] == [777]
            assert await get_devices_for_lines_db([], session, **kwargs) == []
