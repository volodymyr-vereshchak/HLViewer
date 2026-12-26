"""Configuration transfer: no import, restore or undo may delete an archive,
take one out of sight or give it to another customer."""

import asyncio
import copy
import uuid
from datetime import datetime

import pytest
from sqlalchemy import text

from backend.db.engine import async_session_factory
from backend.db.models import HourlyArchive
from backend.db.models.device_catalog_model import CorectorType
from backend.db.models.dpd_cache_model import DpdHourlyArchive
from backend.db.models.dpd_line_model import DpdLine, DpdLineDevice, DpdLineHourlyArchive
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.grmu_branch_model import BranchDataPath, VirtualLine, VirtualLineMember
from backend.db.models.grs_model_model import GrsStation, GrsStationLine
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg, LumgDataPath
from backend.db.models.polling_model import PollDevice
from backend.db.models.weather_model import WeatherPoint, WeatherPointLine
from tests.integration.test_branch_config_transfer import (  # noqa: F401 (fixture)
    _export, rich_branch,
)
from tests.integration.test_config_transfer import (  # noqa: F401 (fixtures)
    _add, _all, _blocking, _done, _get, _import, _section, _set, _undo, _v1, branch, drifted,
)

HOUR = datetime(2026, 3, 5, 5)


def _hour_of(line_id) -> HourlyArchive:
    return HourlyArchive(period=HOUR, volume=1.0, w_volume_dp=0.0, pressure=5.0,
                         temperature=20.0, density=0.7, line_id=line_id)


async def _waiting_for_a_lock() -> None:
    """Until some other connection stands in a queue for a row."""
    async with async_session_factory() as session:
        for _ in range(200):
            if (await session.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock'"
            ))).scalar():
                return
            await session.rollback()
            await asyncio.sleep(0.05)
    raise AssertionError("nobody waited for the loader")


async def _while_loading(row, request):
    """`request` runs while a loader has stored `row` but not committed yet."""
    async with async_session_factory() as loader:
        loader.add(row)
        await loader.flush()
        task = asyncio.create_task(request)
        try:
            await _waiting_for_a_lock()
        finally:
            await loader.commit()
        return await task


# ─── 1. A loader at work ──────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["line", "dpd_line", "device"])
async def test_undo_waits_for_a_loader(admin_client, branch, kind):  # noqa: F811
    """Rows created by the import look unused until the loader commits."""
    file = await _export(admin_client, branch["id"])
    line = file["lumgs"][0]["calcs"][0]["lines"]
    line.append({**line[0], "uid": str(uuid.uuid4()), "line": 9, "name": "Нова"})
    dpd = copy.deepcopy(_section(file, "dpd_lines", "ДПД-Захід"))
    dpd.update(uid=str(uuid.uuid4()), name="ДПД-Нова")
    dpd["devices"][0]["ser_num"] = 1777
    file["dpd_lines"].append(dpd)
    point = copy.deepcopy(_section(file, "enterprises", "ТОВ Млин"))
    point.update(uid=str(uuid.uuid4()), name="ТОВ Нове")
    point["devices"][0]["ser_num"] = 2777
    file["enterprises"].append(point)
    report = await _done(admin_client, file)

    if kind == "line":
        [owner] = await _all(Line, Line.name == "Нова")
        row = _hour_of(owner.id)
    elif kind == "dpd_line":
        [owner] = await _all(DpdLine, DpdLine.name == "ДПД-Нова")
        row = DpdLineHourlyArchive(dpd_line_id=owner.id, stamp=HOUR)
    else:
        [owner] = await _all(DpdDevice, DpdDevice.ser_num == 2777)
        row = DpdHourlyArchive(device_id=owner.id, stamp=HOUR)
    undone = await _while_loading(
        row, _undo(admin_client, branch["id"], report["snapshot_id"]))
    assert undone["applied"]
    assert await _get(type(owner), owner.id) is not None
    assert len(await _all(type(row))) == 1
    if kind == "device":
        assert undone["local_only"]["enterprise"] == ["ТОВ Нове (№2777 ВЕГА-1.01 кан.0)"]


async def test_restore_waits_for_a_loader(admin_client, drifted):  # noqa: F811
    """№8001 has nothing stored until the loader commits."""
    [device] = await _all(DpdDevice, DpdDevice.ser_num == 8001)
    report = await _while_loading(
        DpdHourlyArchive(device_id=device.id, stamp=HOUR),
        _done(admin_client, drifted["source"], mode="restore"))
    assert len(report["local_only"]["enterprise_device"]) == 2
    assert await _all(EnterpriseDevice, EnterpriseDevice.device_id == device.id)


async def test_no_deadlock_with_a_loader(admin_client, branch):  # noqa: F811
    """It goes on to another line of ours after we have started to wait."""
    file = await _export(admin_client, branch["id"])
    lines = file["lumgs"][0]["calcs"][0]["lines"]
    for number in (8, 9):
        lines.append({**lines[0], "uid": str(uuid.uuid4()), "line": number, "name": f"N{number}"})
    report = await _done(admin_client, file)
    low, high = sorted(x.id for x in await _all(Line, Line.name.in_(["N8", "N9"])))
    async with async_session_factory() as loader:
        loader.add(_hour_of(high))
        await loader.flush()
        task = asyncio.create_task(
            _undo(admin_client, branch["id"], report["snapshot_id"]))
        await _waiting_for_a_lock()
        loader.add(_hour_of(low))
        async with asyncio.timeout(10):
            await loader.flush()
            await loader.commit()
    assert (await task)["applied"]
    assert len(await _all(HourlyArchive)) == 2


async def test_an_import_that_changes_keys_takes_no_part_either(
    admin_client, branch  # noqa: F811
):
    """New uids for the lines: an update of a key needs the same lock."""
    file = await _export(admin_client, branch["id"])
    for lumg in file["lumgs"]:
        for calc in lumg["calcs"]:
            for line in calc["lines"]:
                line["uid"] = str(uuid.uuid4())
    file["virtual_lines"], file["gas_routes"], file["device_mappings"] = [], [], []
    for point in file["enterprises"]:
        point["ref"] = None
    low, *_, high = sorted(x.id for x in await _all(Line))
    async with async_session_factory() as loader:
        loader.add(_hour_of(high))
        await loader.flush()
        task = asyncio.create_task(_done(admin_client, file))
        await _waiting_for_a_lock()
        loader.add(_hour_of(low))
        async with asyncio.timeout(10):
            await loader.flush()
            await loader.commit()
    assert (await task)["applied"]


# ─── 2. One identity of a corrector ───────────────────────────────────────────


async def _untouched(client, branch, source) -> None:  # noqa: F811
    links = [(x.id, x.device_id) for x in await _all(EnterpriseDevice)]
    devices, cards = len(await _all(DpdDevice)), len(await _all(PollDevice))
    await _add(DpdHourlyArchive(device_id=branch["device2003"], stamp=HOUR))
    for mode in ("update", "restore"):
        report = await _done(client, source, mode=mode)
        assert (report["created"], report["changes"]) == ({}, [])
        assert any("прилад і його архів залишено" in w for w in report["warnings"])
    assert [(x.id, x.device_id) for x in await _all(EnterpriseDevice)] == links
    assert (len(await _all(DpdDevice)), len(await _all(PollDevice))) == (devices, cards)


async def test_a_corrector_known_by_codes_only(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    await _set(DpdDevice, branch["device2003"], corector_type_id=None, mf_dev=16, type_dev=1)
    await _untouched(admin_client, branch, source)


async def test_a_corrector_under_a_model_sharing_the_codes(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    model = await _get(CorectorType, branch["ct"])
    [twin] = await _add(CorectorType(
        manufacturer_id=model.manufacturer_id, model_name="ВЕГА-1.01 нова", type_dev=1))
    await _set(DpdDevice, branch["device2003"], corector_type_id=twin)
    await _untouched(admin_client, branch, source)


async def test_hiding_an_archive_is_asked_about(admin_client, branch):  # noqa: F811
    """The file has another corrector at the point on the same date."""
    source = await _export(admin_client, branch["id"])
    source["poll_devices"] = []
    _section(source, "enterprises", "ТОВ Млин")["devices"][0]["ser_num"] = 7777
    assert (await _import(admin_client, source, apply=False))["conflicts"] == []
    await _add(DpdHourlyArchive(device_id=branch["device2003"], stamp=HOUR))

    [conflict] = _blocking(await _import(admin_client, source))
    assert (conflict["entity"], conflict["reason"]) == ("enterprise", "archive_hidden")
    assert conflict["can_confirm"] and not conflict["can_create"]
    assert "№2003" in conflict["message"]
    [link] = await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == branch["mill"])
    assert link.device_id == branch["device2003"]

    report = await _done(
        admin_client, source, decisions={conflict["key"]: {"confirm": True}})
    assert [c["blocking"] for c in report["conflicts"]] == [False]


async def test_undo_asks_before_hiding_what_was_read_since(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    mill = _section(source, "enterprises", "ТОВ Млин")
    mill["devices"].append({**mill["devices"][0], "ser_num": 2050,
                            "installed_from": "2025-01-01T07:00:00"})
    report = await _done(admin_client, source)
    [device] = await _all(DpdDevice, DpdDevice.ser_num == 2050)
    await _add(DpdHourlyArchive(device_id=device.id, stamp=HOUR))
    [conflict] = _blocking(await _undo(admin_client, branch["id"], report["snapshot_id"]))
    assert conflict["reason"] == "archive_hidden" and "№2050" in conflict["message"]
    resp = await admin_client.post(
        f"/grmu_branch/{branch['id']}/config-snapshots/{report['snapshot_id']}/apply",
        params={"dry_run": False}, json={"decisions": {conflict["key"]: {"confirm": True}}})
    assert resp.json()["applied"] and len(await _all(DpdHourlyArchive)) == 1


# ─── 3. A corrector that moved ────────────────────────────────────────────────


@pytest.mark.parametrize("known_uids", [False, True])
@pytest.mark.parametrize("section, old, new, model", [
    ("enterprises", "ТОВ Млин", "ТОВ Інше", Enterprise),
    ("dpd_lines", "ДПД-Захід", "ДПД-Інша", DpdLine)])
async def test_a_moved_corrector_is_no_rename(
    admin_client, branch, section, old, new, model, known_uids  # noqa: F811
):
    """The old point is gone from the file; its corrector stands at a new one."""
    file = await _export(admin_client, branch["id"])
    row = _section(file, section, old)
    row.update(uid=str(uuid.uuid4()), name=new)
    file["poll_devices"], file["virtual_lines"] = [], []
    renamed = copy.deepcopy(file)
    row["devices"][0]["installed_from"] = "2026-03-01T07:00:00"
    if not known_uids:
        file, renamed = _v1(file), _v1(renamed)

    [conflict] = _blocking(await _import(admin_client, file))
    assert conflict["reason"] == "contradiction" and conflict["can_create"]
    mine = branch["mill"] if section == "enterprises" else branch["dpd2"]
    assert [c["id"] for c in conflict["candidates"]] == [mine]
    if known_uids:                  # test_config_transfer_untidy.py: the same date
        return
    # The same corrector on the same date: taken for a rename.
    report = await _done(admin_client, renamed)
    assert report["conflicts"] == [] and report["created"] == {}
    assert old not in [getattr(r, "enterprise_name", None) or getattr(r, "name", None)
                       for r in await _all(model)]


# ─── 4. Active data paths ─────────────────────────────────────────────────────


async def test_an_active_path_is_kept(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    [ours], [lumg] = await _all(BranchDataPath), await _all(LumgDataPath)
    old = {BranchDataPath: ours.path, LumgDataPath: lumg.path}
    for row in (ours, lumg):
        await _set(type(row), row.id, active=True)
    source["branch"]["data_path"] = {"path": "data/other", "active": False}
    source["lumgs"][0]["data_path"] = {"path": "data/other", "active": True}
    for mode in ("update", "restore"):
        report = await _done(admin_client, source, mode=mode)
        assert report["changes"] == []
        assert {(c["reason"], c["entity"], c["blocking"]) for c in report["conflicts"]} == {
            ("path_kept", "branch_data_path", False), ("path_kept", "lumg_data_path", False)}
        assert all("data/other" in c["message"] for c in report["conflicts"])
        for model, path in old.items():
            [row] = await _all(model)
            assert (row.path, row.active) == (path, True)

    # An inactive one follows the file and stays inactive; undo brings the
    # old one back, active as it is by then or not.
    for row in (ours, lumg):
        await _set(type(row), row.id, active=False)
    report = await _done(admin_client, source)
    for model in old:
        [row] = await _all(model)
        assert (row.path, row.active) == ("data/other", False)
        await _set(model, row.id, active=True)
    await _undo(admin_client, branch["id"], report["snapshot_id"])
    for model, path in old.items():
        [row] = await _all(model)
        assert (row.path, row.active) == (path, False)


# ─── What undo leaves alone ───────────────────────────────────────────────────


async def test_undo_keeps_what_was_entered_by_hand(admin_client, branch):  # noqa: F811
    report = await _done(admin_client, await _export(admin_client, branch["id"]))
    [device] = await _add(DpdDevice(ser_num=9998, corector_type_id=branch["ct"], ch_num=0))
    rows = [
        DpdLineDevice(dpd_line_id=branch["dpd2"], ser_num=9999, ch_num=0,
                      corector_type_id=branch["ct"], installed_from=datetime(2026, 11, 1)),
        EnterpriseDevice(enterprise_id=branch["mill"], device_id=device,
                         installed_from=datetime(2026, 11, 1)),
    ]
    ids = await _add(*rows)
    [ring] = await _all(VirtualLine, VirtualLine.name == "Кільце-1")
    [member] = await _add(VirtualLineMember(virtual_line_id=ring.id, line_id=branch["line3"]))
    undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
    assert undone["applied"] and undone["removed"] == {}
    assert await _get(DpdLineDevice, ids[0]) and await _get(EnterpriseDevice, ids[1])
    assert await _get(VirtualLineMember, member)
    assert "№9999" in undone["local_only"]["dpd_line_device"][0]
    assert "№9998" in undone["local_only"]["enterprise_device"][0]


@pytest.mark.parametrize("used_by", ["weather", "grs"])
async def test_lines_in_weather_and_grs_groups_are_in_use(
    admin_client, branch, used_by  # noqa: F811
):
    """Those tables name a line without a foreign key."""
    file = await _export(admin_client, branch["id"])
    lines = file["lumgs"][0]["calcs"][0]["lines"]
    lines.append({**lines[0], "uid": str(uuid.uuid4()), "line": 9, "name": "Нова"})
    report = await _done(admin_client, file)
    [line] = await _all(Line, Line.name == "Нова")
    if used_by == "weather":
        [point] = await _add(WeatherPoint(
            branch_id=branch["id"], name="Точка", latitude=48.0, longitude=35.0))
        await _add(WeatherPointLine(point_id=point, line_kind="physical", line_id=line.id))
    else:
        [station] = await _add(GrsStation(branch_id=branch["id"], name="ГРС"))
        await _add(GrsStationLine(station_id=station, line_kind="physical", line_id=line.id))
    undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
    assert undone["applied"] and undone["local_only"]["gas_volume_line"] == ["Нова"]
    assert await _get(Line, line.id) is not None


async def test_followed_alarms_do_not_keep_a_lumg_or_a_line(
    admin_client, branch  # noqa: F811
):
    """What users follow goes with the row; the rest of their choice stays."""
    file = await _export(admin_client, branch["id"])
    lumg = file["lumgs"][0]
    lines = lumg["calcs"][0]["lines"]
    lines.append({**lines[0], "uid": str(uuid.uuid4()), "line": 9, "name": "Нова"})
    file["lumgs"].append({**lumg, "uid": str(uuid.uuid4()), "name": "Новий ЛУМГ",
                          "calcs": [], "eis_codes": [], "data_paths": []})
    report = await _done(admin_client, file)
    [line] = await _all(Line, Line.name == "Нова")
    [made] = await _all(Lumg, Lumg.name == "Новий ЛУМГ")
    resp = await admin_client.put("/notify/settings", json={"scope": {
        "branch_ids": [branch["id"]], "lumg_ids": [made.id], "line_ids": [line.id]}})
    assert resp.status_code == 200, resp.text
    undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
    assert undone["applied"]
    assert (undone["removed"]["lumg"], undone["removed"]["gas_volume_line"]) == (1, 1)
    assert await _get(Line, line.id) is None and await _get(Lumg, made.id) is None
    scope = (await admin_client.get("/notify/settings")).json()["scope"]
    assert scope == {"branch_ids": [branch["id"]], "lumg_ids": [], "line_ids": []}


async def test_undo_keeps_a_created_point_that_shows_an_archive(
    admin_client, branch  # noqa: F811
):
    """Nothing refers to the point itself: its archive is its corrector's. No
    card here, so only that check can keep it."""
    file = await _export(admin_client, branch["id"])
    point = copy.deepcopy(_section(file, "enterprises", "ТОВ Млин"))
    point.update(uid=str(uuid.uuid4()), name="ТОВ Нове")
    point["devices"][0]["ser_num"] = 2060
    file["enterprises"].append(point)
    report = await _done(admin_client, file)
    [device] = await _all(DpdDevice, DpdDevice.ser_num == 2060)
    await _add(DpdHourlyArchive(device_id=device.id, stamp=HOUR))
    undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
    assert undone["applied"]
    assert undone["local_only"]["enterprise"] == ["ТОВ Нове (№2060 ВЕГА-1.01 кан.0)"]
    [new] = await _all(Enterprise, Enterprise.enterprise_name == "ТОВ Нове")
    assert [x.device_id for x in await _all(
        EnterpriseDevice, EnterpriseDevice.enterprise_id == new.id)] == [device.id]
