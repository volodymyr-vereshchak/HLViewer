"""Configuration transfer of what real databases hold: histories nobody
checked, correctors without codes or serials, points saved again on the screen.

A file exported from any state our screens and imports can produce loads into
an empty server. What is wrong inside it is told about, not refused.
"""

import copy
import uuid
from datetime import datetime

import pytest
from sqlalchemy import delete

from backend.db.engine import async_session_factory
from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_cache_model import DpdHourlyArchive
from backend.db.models.dpd_line_model import DpdLine, DpdLineDevice
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.gas_route_model import GasRoute, GasRouteMember
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.grmu_branch_model import GrmuBranch, VirtualLine, VirtualLineMember
from backend.db.models.line_model import Line
from backend.db.models.polling_model import PollDevice
from tests.integration.test_branch_config_transfer import (  # noqa: F401 (fixture)
    _export, _own_correctors, rich_branch,
)
from tests.integration.test_config_transfer import (  # noqa: F401 (fixture)
    _add, _all, _blocking, _done, _get, _import, _same, _section, _set, _undo, _v1, _wipe,
    branch,
)

EPOCH = datetime(2000, 1, 1)


async def _point(branch_id, name, *stays, card=None) -> int:
    """A point with its history: (device, installed_from[, removed_at])."""
    [point] = await _add(Enterprise(branch_id=branch_id, enterprise_name=name))
    await _add(*[EnterpriseDevice(
        enterprise_id=point, device_id=stay[0], installed_from=stay[1],
        removed_at=stay[2] if len(stay) > 2 else None) for stay in stays])
    if card:
        await _add(PollDevice(enterprise_id=point, phone=card))
    return point


async def _screen_point(client, branch_id, name, *devices) -> None:
    resp = await client.post("/enterprise-mappings/", json={
        "branch_id": branch_id, "enterprise_name": name, "devices": list(devices)})
    assert resp.status_code == 201, resp.text


async def _twin_model(branch) -> int:  # noqa: F811
    """Another model with the codes of ВЕГА-1.01."""
    model = await _get(CorectorType, branch["ct"])
    [twin] = await _add(CorectorType(
        manufacturer_id=model.manufacturer_id, model_name="ВЕГА-інша", type_dev=model.type_dev))
    return twin


# ─── Any state loads into an empty server ─────────────────────────────────────


async def _shared_codes(client, branch):  # noqa: F811
    twin = await _twin_model(branch)
    await _screen_point(client, branch["id"], "Під іншою моделлю", {
        "ser_num": 2003, "corector_type_id": twin, "installed_from": "2024-01-01T00:00:00"})
    [device] = await _all(DpdDevice, DpdDevice.corector_type_id == twin)
    await _add(PollDevice(dpd_device_id=device.id, phone="+380991112233", note="друга"))
    return ["№2003 ВЕГА-1.01 кан.0 і №2003 ВЕГА-інша кан.0"]


async def _no_codes(client, branch):  # noqa: F811
    """Ізодром, twice: two makers ДПД does not know, spelled alike, with a
    model of the same name and the same serial."""
    makers = await _add(
        Manufacturer(short_name="Ізодром", full_name="Ізодром ТОВ"),
        Manufacturer(short_name="Iзодром", full_name="Iзодром ПП"))
    for i, maker in enumerate(makers):
        [model] = await _add(CorectorType(manufacturer_id=maker, model_name="ОЕ-22ДМ"))
        [device] = await _add(DpdDevice(ser_num=1103, corector_type_id=model))
        await _point(branch["id"], f"Ізодром {i}", (device, EPOCH))
        await _add(PollDevice(dpd_device_id=device, phone=f"+38050000000{i}"))
    return []


async def _no_model(client, branch):  # noqa: F811
    await _screen_point(client, branch["id"], "Без моделі й кодів", {
        "ser_num": 55, "installed_from": "2000-01-01T00:00:00"})
    await _screen_point(client, branch["id"], "Лише коди", {
        "ser_num": 56, "mf_dev": 90, "type_dev": 91, "installed_from": "2000-01-01T00:00:00"})
    return []


async def _empty_serials(client, branch):  # noqa: F811
    [device] = await _add(DpdDevice(ser_num=0, corector_type_id=branch["ct"]))
    for name in ("Нуль 1", "Нуль 2", "Нуль 3"):
        await _point(branch["id"], name, (device, EPOCH))
    return ["«Нуль 1» і «Нуль 2»", "«Нуль 1» і «Нуль 3»", "«Нуль 2» і «Нуль 3»"]


async def _same_serials(client, branch):  # noqa: F811
    [maker] = await _add(Manufacturer(short_name="Інший", full_name="Інший ТОВ", mf_dev=4))
    [model] = await _add(CorectorType(manufacturer_id=maker, model_name="ВЕГА-1.01", type_dev=1))
    [device] = await _add(DpdDevice(ser_num=2003, corector_type_id=model))
    await _point(branch["id"], "Той самий номер", (device, EPOCH))
    return []


async def _overlapping(client, branch):  # noqa: F811
    """What an Excel import leaves: the corrector went on, the old point keeps
    it; and a removal before the next installation is given out of order."""
    mill = branch["device2003"]
    [second] = await _add(DpdDevice(ser_num=2004, corector_type_id=branch["ct"]))
    await _point(branch["id"], "Наступне місце", (mill, datetime(2024, 6, 1)))
    await _point(branch["id"], "Навиворіт",
                 (second, datetime(2024, 1, 1), datetime(2023, 1, 1)),
                 (second, datetime(2025, 1, 1), datetime(2025, 2, 1)))
    return ["«Наступне місце» і «ТОВ Млин»"]


async def _removed(client, branch):  # noqa: F811
    [device] = await _add(DpdDevice(ser_num=2005, corector_type_id=branch["ct"]))
    await _point(branch["id"], "Знято", (device, EPOCH, datetime(2024, 1, 1)))
    await _add(PollDevice(dpd_device_id=device, phone="+380661112233"))
    return []


async def _nameless(client, branch):  # noqa: F811
    """Points without correctors, equal names, empty names, empty fields."""
    for _ in range(2):
        await _point(branch["id"], "Без коректора", card="+380671112233")
    await _point(branch["id"], "")
    await _point(branch["id"], "")
    [dpd] = await _add(DpdLine(branch_id=branch["id"], name=""))
    [ring] = await _add(VirtualLine(branch_id=branch["id"], name=""))
    await _add(VirtualLineMember(virtual_line_id=ring, dpd_line_id=dpd),
               GasRoute(branch_id=branch["id"], number="0"),
               GasVolumeCalc(lumg_id=branch["lumg2"], address=0, name="", c_time=7))
    await _set(Line, branch["line3"], name="")
    return []


STATES = [_shared_codes, _no_codes, _no_model, _empty_serials, _same_serials, _overlapping,
          _removed, _nameless]


async def _everything(client, branch):  # noqa: F811
    return [text for make in STATES for text in await make(client, branch)]


@pytest.mark.parametrize("make", [*STATES, _everything], ids=lambda m: m.__name__.strip("_"))
async def test_an_untidy_branch_loads_into_an_empty_server(
    admin_client, branch, make  # noqa: F811
):
    told = await make(admin_client, branch)
    source = await _export(admin_client, branch["id"])
    # Back onto itself: nothing to do and nothing to ask.
    itself = await _import(admin_client, source, apply=False, mode="restore")
    assert itself["errors"] == itself["changes"] == itself["created_rows"] == []
    assert not any(c["blocking"] for c in itself["conflicts"])

    await _wipe()
    report = await _done(admin_client, source)
    for text in told:
        assert any(text in w for w in report["warnings"]), (text, report["warnings"])
    copied = await _export(admin_client, report["branch_id"])
    source["branch"]["data_path"]["active"] = False
    source["lumgs"][0]["data_path"]["active"] = False
    for card in source["poll_devices"]:
        card["auto_poll"] = False
    for bundle in (source, copied):             # equal names and serials have no order
        bundle["poll_devices"].sort(key=lambda c: repr((c["target"], c["phone"])))
    assert _same(copied, source)

    again = await _done(admin_client, copied, mode="restore")
    assert again["created"] == again["updated"] == again["removed"] == {}
    undone = await _undo(admin_client, report["branch_id"], again["snapshot_id"])
    assert undone["applied"] and undone["changes"] == []


async def test_version_1_with_points_that_look_the_same(admin_client, branch):  # noqa: F811
    await _nameless(admin_client, branch)
    source = _v1(await _export(admin_client, branch["id"]))
    source["enterprises"].append(copy.deepcopy(_section(source, "enterprises", "ТОВ Млин")))
    await _wipe()
    # Such a file names no manufacturers; the catalogue is there already.
    [maker] = await _add(Manufacturer(short_name="РадмирТех", full_name="РадмирТех ТОВ", mf_dev=16))
    await _add(CorectorType(manufacturer_id=maker, model_name="ВЕГА-1.01", type_dev=1),
               CorectorType(manufacturer_id=maker, model_name="ВЕГА-2", type_dev=2))
    report = await _done(admin_client, source)
    assert len(await _all(Enterprise)) == len(source["enterprises"])
    assert any("«ТОВ Млин» і «ТОВ Млин»" in w for w in report["warnings"])


async def test_two_models_declared_one(admin_client, branch):  # noqa: F811
    """Then they are one corrector here, with room for one card."""
    await _shared_codes(admin_client, branch)
    source = await _export(admin_client, branch["id"])
    # At one point after the other, so that nothing clashes.
    _section(source, "enterprises", "ТОВ Млин")["devices"][0]["removed_at"] = "2024-03-01T00:00:00"
    _section(source, "enterprises", "Під іншою моделлю")["devices"][0]["installed_from"] = (
        "2024-03-01T00:00:00")
    await _wipe()
    [maker] = await _add(Manufacturer(short_name="РадмирТех", full_name="РадмирТех ТОВ", mf_dev=16))
    [model] = await _add(CorectorType(manufacturer_id=maker, model_name="Своя", type_dev=1))
    asked = _blocking(await _import(admin_client, source, apply=False))
    assert {c["reason"] for c in asked} == {"catalog"} and len(asked) == 2
    report = await _done(admin_client, source,
                         decisions={c["key"]: {"use": model} for c in asked})
    [device] = await _all(DpdDevice, DpdDevice.ser_num == 2003)
    [card] = await _all(PollDevice, PollDevice.dpd_device_id == device.id)
    [said] = [w for w in report["warnings"] if "лише одна" in w]
    assert "ВЕГА-1.01" in said and "ВЕГА-інша" in said
    assert ({"+380503334455", "+380991112233"} - {card.phone}).pop() in said


# ─── A clash that the file and this server make together ──────────────────────


async def test_a_corrector_that_another_branch_still_has(admin_client, branch):  # noqa: F811
    """The first branch never recorded the removal: refused, saying where to
    go; done there, the import goes on."""
    source = await _export(admin_client, branch["id"])
    second = _own_correctors(source)
    second["branch"].update(uid=str(uuid.uuid4()), name="Друга")
    second["poll_devices"] = []
    corrector = _section(source, "enterprises", "ТОВ Млин")["devices"][0]
    _section(second, "enterprises", "ТОВ Млин").update(name="ТОВ Новий Млин", devices=[
        {**corrector, "installed_from": "2026-01-01T00:00:00"}])
    report = await _import(admin_client, second)
    [error] = report["errors"]
    for text in ("№2003", "ТОВ Новий Млин", "у філії «Джерельна філія» відкрийте точку «ТОВ Млин»",
                 "дату зняття", "01.01.2026 00:00"):
        assert text in error, (text, error)

    [link] = await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == branch["mill"])
    await _set(EnterpriseDevice, link.id, removed_at=datetime(2026, 1, 1))
    await _done(admin_client, second)


# ─── A moved corrector with the default date ──────────────────────────────────


@pytest.mark.parametrize("section, old, new, model", [
    ("enterprises", "ТОВ Млин", "ТОВ Інше", Enterprise),
    ("dpd_lines", "ДПД-Захід", "ДПД-Інша", DpdLine)])
async def test_the_same_default_date_says_nothing(
    admin_client, branch, section, old, new, model  # noqa: F811
):
    links = await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == branch["mill"])
    await _set(EnterpriseDevice, links[0].id, installed_from=EPOCH)
    [link] = await _all(DpdLineDevice, DpdLineDevice.dpd_line_id == branch["dpd2"])
    await _set(DpdLineDevice, link.id, installed_from=EPOCH)
    mine = branch["mill"] if section == "enterprises" else branch["dpd2"]
    column = "enterprise_name" if model is Enterprise else "name"
    file = await _export(admin_client, branch["id"])
    file["poll_devices"], file["virtual_lines"] = [], []
    row = _section(file, section, old)
    row["name"] = new

    # The row is known here: a rename and nothing else.
    report = await _import(admin_client, file, apply=False)
    assert report["conflicts"] == [] and not any("→" in w for w in report["warnings"])

    # Unknown, while the other rows are known: asked.
    row["uid"] = str(uuid.uuid4())
    [conflict] = _blocking(await _import(admin_client, file))
    assert conflict["reason"] == "contradiction" and conflict["can_create"]
    assert [c["id"] for c in conflict["candidates"]] == [mine]
    assert getattr(await _get(model, mine), column) == old
    await _done(admin_client, file, decisions={conflict["key"]: {"use": mine}})
    assert getattr(await _get(model, mine), column) == new

    # Nothing is known yet: carried over and listed.
    await _set(model, mine, **{column: old})
    report = await _done(admin_client, _v1(file))
    assert report["conflicts"] == []
    [said] = [w for w in report["warnings"] if "→" in w]
    assert f"«{old}» → «{new}»" in said and "переставили" in said
    assert "справжню дату встановлення" in said and "«Створити новий»" in said
    assert ("дату зняття" in said) == (model is Enterprise)     # a line has none


async def test_the_steps_of_the_warning_work(admin_client, branch):  # noqa: F811
    """A corrector moved at the source, both dates the default: what the
    warning says to do keeps the old point and its history."""
    [link] = await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == branch["mill"])
    await _set(EnterpriseDevice, link.id, installed_from=EPOCH)
    file = _v1(await _export(admin_client, branch["id"]))
    row = _section(file, "enterprises", "ТОВ Млин")
    row["name"] = "ТОВ Інше"
    file["poll_devices"] = []

    # 1. The removal here. It alone must be enough for a question.
    moved = datetime(2026, 1, 1)
    await _set(EnterpriseDevice, link.id, removed_at=moved)
    [conflict] = _blocking(await _import(admin_client, file))
    assert conflict["reason"] == "contradiction" and conflict["can_create"]
    # "New" is not enough yet: the dates are equal.
    report = await _import(admin_client, file, decisions={conflict["key"]: {"create": True}})
    [error] = report["errors"]
    for text in ("Дати встановлення однакові", "дату його зняття", "у точці «ТОВ Інше» — справжню",
                 "вивантажте файл знову"):
        assert text in error, (text, error)
    assert "приберіть" not in error

    # 2 and 3. The real date in the file, and a new point.
    row["devices"][0]["installed_from"] = moved.isoformat()
    [conflict] = _blocking(await _import(admin_client, file))
    await _done(admin_client, file, decisions={conflict["key"]: {"create": True}})
    assert (await _get(Enterprise, branch["mill"])).enterprise_name == "ТОВ Млин"
    assert (await _get(EnterpriseDevice, link.id)).removed_at == moved
    [new] = await _all(Enterprise, Enterprise.enterprise_name == "ТОВ Інше")
    [stay] = await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == new.id)
    assert stay.device_id == link.device_id and stay.installed_from == moved


async def test_two_cards_for_one_corrector(admin_client, branch):  # noqa: F811
    """One is kept, the other is named; the file is not refused for it."""
    file = await _export(admin_client, branch["id"])
    card = next(c for c in file["poll_devices"] if c["target"]["kind"] == "dpd_device")
    file["poll_devices"].append({**copy.deepcopy(card), "phone": "+380990000001"})
    await _wipe()
    report = await _done(admin_client, file)
    [said] = [w for w in report["warnings"] if "лише одна" in w]
    assert "+380990000001" in said
    [kept] = await _all(PollDevice, PollDevice.dpd_device_id.is_not(None))
    assert kept.phone == card["phone"]


# ─── Undo after a point was saved on the screen ───────────────────────────────


async def test_undo_knows_entries_saved_again(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    file = copy.deepcopy(source)
    for section, name, serial in (("enterprises", "ТОВ Млин", 2050), ("dpd_lines", "ДПД-Захід", 2051)):
        devices = _section(file, section, name)["devices"]
        devices.append({**devices[0], "ser_num": serial, "installed_from": "2025-01-01T07:00:00"})
    line = file["lumgs"][0]["calcs"][0]["lines"][0]
    ref = {"kind": "physical", "uid": line["uid"]}
    _section(file, "virtual_lines", "Кільце-2")["members"].append({"ref": ref, "sort_order": 5})
    for route in file["gas_routes"]:
        route["members"] = [m for m in route["members"] if m["ref"]["uid"] != line["uid"]]
    extra = {"ref": ref, "is_reference": False, "sort_order": 5}
    await _done(admin_client, file, mode="restore")
    without = await _export(admin_client, branch["id"])
    _section(file, "gas_routes", "008", "number")["members"].append(extra)
    report = await _done(admin_client, file)
    assert report["created"] == {"gas_route_member": 1}
    snapshots = (await admin_client.get(
        f"/grmu_branch/{branch['id']}/config-snapshots")).json()

    # The screens write every entry anew. One more is entered by hand.
    [byhand] = await _add(DpdDevice(ser_num=2052, corector_type_id=branch["ct"]))
    async with async_session_factory() as session:
        for model, owner in ((EnterpriseDevice, None), (DpdLineDevice, None),
                             (VirtualLineMember, None), (GasRouteMember, None)):
            rows = [r.model_dump(exclude={"id"}) for r in await _all(model)]
            await session.execute(delete(model))
            session.add_all([model(**row) for row in rows])
        session.add(EnterpriseDevice(enterprise_id=branch["mill"], device_id=byhand,
                                     installed_from=datetime(2026, 1, 1)))
        await session.commit()

    undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
    assert undone["applied"] and undone["removed"] == {"gas_route_member": 1}
    undone = await _undo(admin_client, branch["id"], snapshots[-1]["id"])
    assert undone["applied"]
    assert undone["removed"]["enterprise_device"] == undone["removed"]["dpd_line_device"] == 1
    assert undone["removed"]["virtual_line_member"] == 1
    assert ["№2052" in x for x in undone["local_only"]["enterprise_device"]] == [True]

    await _all(DpdDevice)
    async with async_session_factory() as session:
        await session.execute(delete(EnterpriseDevice).where(EnterpriseDevice.device_id == byhand))
        await session.commit()
    assert _same(await _export(admin_client, branch["id"]), source)
    assert not _same(without, source)


async def test_the_screen_itself(admin_client, branch):  # noqa: F811
    """Through its own endpoints, minutes cut off as they do it."""
    file = await _export(admin_client, branch["id"])
    for section, name, serial in (("enterprises", "ТОВ Млин", 2050), ("dpd_lines", "ДПД-Захід", 2051)):
        devices = _section(file, section, name)["devices"]
        devices.append({**devices[0], "ser_num": serial, "installed_from": "2025-01-01T07:30:00"})
    report = await _done(admin_client, file)
    fields = ("ser_num", "corector_type_id", "ch_num", "installed_from", "removed_at")
    for path, row_id in (("enterprise-mappings", branch["mill"]), ("dpd_lines", branch["dpd2"])):
        row = next(x for x in (await admin_client.get(f"/{path}/")).json() if x["id"] == row_id)
        body = {"devices": [{k: d[k] for k in fields if k in d} for d in row["devices"]]}
        if path == "dpd_lines":
            body = {**{k: v for k, v in row.items() if k not in ("id", "gsm")}, **body}
        resp = await admin_client.patch(f"/{path}/{row_id}", json=body)
        assert resp.status_code == 200, resp.text
    undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
    assert undone["removed"]["enterprise_device"] == undone["removed"]["dpd_line_device"] == 1
    assert len(await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == branch["mill"])) == 1
    assert len(await _all(DpdLineDevice, DpdLineDevice.dpd_line_id == branch["dpd2"])) == 1


async def test_undo_still_asks_about_an_archive(admin_client, branch):  # noqa: F811
    """Recognised by content, but it shows what was read since."""
    file = await _export(admin_client, branch["id"])
    devices = _section(file, "enterprises", "ТОВ Млин")["devices"]
    devices.append({**devices[0], "ser_num": 2050, "installed_from": "2025-01-01T07:00:00"})
    report = await _done(admin_client, file)
    [device] = await _all(DpdDevice, DpdDevice.ser_num == 2050)
    await _add(DpdHourlyArchive(device_id=device.id, stamp=datetime(2026, 1, 1)))
    [link] = await _all(EnterpriseDevice, EnterpriseDevice.device_id == device.id)
    async with async_session_factory() as session:
        await session.execute(delete(EnterpriseDevice).where(EnterpriseDevice.id == link.id))
        session.add(EnterpriseDevice(**link.model_dump(exclude={"id"})))
        await session.commit()
    [conflict] = _blocking(await _undo(admin_client, branch["id"], report["snapshot_id"]))
    assert conflict["reason"] == "archive_hidden"
