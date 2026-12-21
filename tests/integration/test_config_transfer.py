"""Configuration transfer, format version 2: identities, conflicts, restore, undo.

The basic round trip and the refusals are in test_branch_config_transfer.py,
whose branch this module fills up further. Most tests load a branch's file back
onto the branch itself, the way a lost configuration is restored.
"""

import copy
import json
import logging
import uuid
from datetime import date, datetime

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlmodel import SQLModel

from backend.db.engine import async_session_factory
from backend.db.models import HourlyArchive
from backend.db.models.config_transfer_model import BranchConfigSnapshot, ConfigUidAlias
from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_cache_model import DpdDailyArchive, DpdHourlyArchive
from backend.db.models.dpd_line_model import DpdLine, DpdLineDevice
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.gas_route_model import GasRoute, GasRouteMember
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.grmu_branch_model import (
    BranchConfigMapping, BranchDataPath, GrmuBranch, GrmuBranchDpdCredential,
    VirtualLine, VirtualLineMember,
)
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg, LumgEisCode
from backend.db.models.polling_model import PollAgent, PollAgentDevice, PollDevice
from tests.conftest import ADMIN_USERNAME
from tests.integration.test_branch_config_transfer import (  # noqa: F401 (fixture)
    SOURCE_NAME, _export, _own_correctors, rich_branch,
)

CARD_PASSWORD, WRITE_PASSWORD = "gsm-secret-7", "wr-secret-9"


@pytest_asyncio.fixture
async def branch(rich_branch) -> dict:  # noqa: F811
    """rich_branch with a second row of every kind, all three kinds of poll
    cards and a CFG name."""
    bid = rich_branch["branch"]
    async with async_session_factory() as session:
        ct = (await session.execute(
            select(CorectorType).where(CorectorType.model_name == "ВЕГА-1.01"))).scalars().one()
        lumg = Lumg(name="ЛУМГ-2", branch_id=bid)
        session.add(lumg)
        await session.flush()
        session.add(LumgEisCode(lumg_id=lumg.id, eis_code="EIS-9"))
        calc = GasVolumeCalc(lumg_id=lumg.id, address=40, name="Обчислювач 40", c_time=7)
        session.add(calc)
        await session.flush()
        line = Line(gas_volume_calc_id=calc.id, line=1, name="Лінія 3", meter=False)
        dpd = DpdLine(branch_id=bid, name="ДПД-Захід")
        ring = VirtualLine(branch_id=bid, name="Кільце-2")
        route = GasRoute(branch_id=bid, number="008")
        device = DpdDevice(ser_num=2003, corector_type_id=ct.id, ch_num=0)
        point = Enterprise(branch_id=bid, enterprise_name="ТОВ Млин")
        for row in (line, dpd, ring, route, device, point):
            session.add(row)
        await session.flush()
        session.add(DpdLineDevice(dpd_line_id=dpd.id, ser_num=1003, corector_type_id=ct.id,
                                  ch_num=0, installed_from=datetime(2024, 1, 1)))
        session.add(VirtualLineMember(virtual_line_id=ring.id, line_id=line.id))
        session.add(GasRouteMember(route_id=route.id, line_id=line.id, is_reference=True))
        session.add(EnterpriseDevice(enterprise_id=point.id, device_id=device.id,
                                     installed_from=datetime(2024, 1, 1)))
        first = (await session.execute(
            select(Enterprise).where(Enterprise.enterprise_name == "ТОВ Завод"))).scalars().one()
        cards = [
            PollDevice(enterprise_id=first.id, phone="+380501112233", auto_poll=True,
                       poll_cron="0 8 * * *", protocol_id=54, note="під'їзд",
                       device_password=CARD_PASSWORD, write_password=WRITE_PASSWORD,
                       detected_model="ВЕГА", last_status="ok", last_rows={"hour": 5}),
            PollDevice(dpd_line_id=dpd.id, phone="+380502223344", auto_poll=False),
            PollDevice(dpd_device_id=device.id, phone="+380503334455", priority=3),
        ]
        agent = PollAgent(name="АРМ", key_hash="x")
        for row in (*cards, agent, BranchConfigMapping(
                branch_id=bid, gis_name="GIS-1", lumg_id=lumg.id)):
            session.add(row)
        await session.flush()
        session.add(PollAgentDevice(agent_id=agent.id, poll_device_id=cards[0].id))
        await session.commit()
        return {"id": bid, "lumg2": lumg.id, "calc2": calc.id, "line3": line.id,
                "dpd2": dpd.id, "ring2": ring.id, "mill": point.id, "factory": first.id,
                "device2003": device.id, "card": cards[0].id, "ct": ct.id}


# ─── Helpers ──────────────────────────────────────────────────────────────────


async def _import(client, bundle, apply=True, *, decisions=None, **params) -> dict:
    resp = await client.post(
        "/grmu_branch/config-import", params={"dry_run": not apply, **params},
        files={"file": ("b.json", json.dumps(bundle, ensure_ascii=False).encode(),
                        "application/json")},
        data={"decisions": json.dumps(decisions)} if decisions else None)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _done(client, bundle, **kwargs) -> dict:
    report = await _import(client, bundle, **kwargs)
    assert report["applied"], (report["errors"], report["conflicts"])
    return report


async def _undo(client, branch_id, snapshot_id, apply=True) -> dict:
    resp = await client.post(
        f"/grmu_branch/{branch_id}/config-snapshots/{snapshot_id}/apply",
        params={"dry_run": not apply})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _add(*rows) -> list[int]:
    async with async_session_factory() as session:
        for row in rows:
            session.add(row)
        await session.commit()
        return [row.id for row in rows]


async def _set(model, row_id, **values) -> None:
    async with async_session_factory() as session:
        await session.execute(update(model).where(model.id == row_id).values(**values))
        await session.commit()


async def _get(model, row_id):
    async with async_session_factory() as session:
        return await session.get(model, row_id)


async def _all(model, *where):
    async with async_session_factory() as session:
        return list((await session.execute(
            select(model).where(*where).order_by(model.id))).scalars())


async def _wipe() -> None:
    """Another server: the same schema, nothing in it but the calculator types."""
    tables = ", ".join(f'"{t.name}"' for t in SQLModel.metadata.sorted_tables
                       if t.name not in ("app_user", "gas_vol_calc_type"))
    async with async_session_factory() as session:
        await session.execute(text(f"TRUNCATE {tables} CASCADE"))
        await session.commit()


#: Nothing refers to these by id, and a removed one comes back as a new row.
PARTS = ("virtual_line_member", "gas_route_member", "dpd_line_device", "enterprise_device")


async def _dump(*without) -> dict:
    """Every row of every table, down to the passwords."""
    out = {}
    async with async_session_factory() as session:
        for table in SQLModel.metadata.sorted_tables:
            if table.name in without:
                continue
            columns = [c for c in table.columns if c.name not in ("created_at", "updated_at")
                       and not (c.name == "id" and table.name in PARTS)]
            rows = await session.execute(select(*columns))
            out[table.name] = sorted(map(repr, rows.all()))
    return out


def _v1(bundle) -> dict:
    """The same configuration as a version 1 file has it."""
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items()
                    if k not in ("uid", "lumg_uid", "model_uid")}
        return [strip(v) for v in value] if isinstance(value, list) else value

    out = strip(copy.deepcopy(bundle))
    for section in ("catalog", "poll_devices", "config_mappings"):
        out.pop(section, None)
    return {**out, "version": 1, "branch": {**out["branch"], "uid": bundle["branch"]["uid"]}}


def _same(a, b) -> bool:
    return {**a, "exported_at": ""} == {**b, "exported_at": ""}


def _section(bundle, section, name, key="name") -> dict:
    return next(x for x in bundle[section] if x[key] == name)


RENAMED = (
    (Lumg, "name"), (GasVolumeCalc, "name"), (Line, "name"), (DpdLine, "name"),
    (VirtualLine, "name"), (GasRoute, "number"), (Enterprise, "enterprise_name"),
)


async def _rename_everything() -> None:
    async with async_session_factory() as session:
        for model, column in RENAMED:
            for row in (await session.execute(select(model))).scalars():
                setattr(row, column, f"н{row.id}" if column == "number"
                        else f"Інша {model.__name__} {row.id}")
        await session.commit()


# ─── Round trip ───────────────────────────────────────────────────────────────


async def test_every_card_column_is_either_carried_or_left_out():
    from backend.services.config_transfer import bundle as b
    lists = (b.CARD_SWITCHES, b.CARD_SECRETS, b.CARD_SETTINGS, b.CARD_LEFT_OUT)
    names = [name for part in lists for name in part]
    assert sorted(names) == sorted(c.name for c in PollDevice.__table__.columns)


async def test_to_an_empty_server_and_back(admin_client, branch):
    source = await _export(admin_client, branch["id"])
    assert source["version"] == 2
    assert [c["target"]["kind"] for c in source["poll_devices"]] == [
        "dpd", "dpd_device", "enterprise"]
    assert source["config_mappings"][0]["lumg"] == "ЛУМГ-2"
    assert "last_status" not in source["poll_devices"][2]
    await _wipe()

    report = await _done(admin_client, source)
    assert report["created"]["poll_device"] == 3
    assert report["created"]["corector_type"] == 2
    assert report["snapshot_id"] is None
    assert any("повернутися, немає" in w for w in report["warnings"])
    assert any("дзвонити" in w for w in report["warnings"])
    async with async_session_factory() as session:
        assert (await session.execute(
            select(func.count()).select_from(PollAgentDevice))).scalar_one() == 0

    copied = await _export(admin_client, (await _all(GrmuBranch))[0].id)
    # What a new server switches off on purpose.
    source["branch"]["data_path"]["active"] = False
    source["lumgs"][0]["data_path"]["active"] = False
    for card in source["poll_devices"]:
        card["auto_poll"] = False
    assert _same(copied, source)

    again = await _done(admin_client, copied, mode="restore")
    assert again["created"] == again["updated"] == again["removed"] == {}
    assert again["changes"] == again["conflicts"] == []


async def test_a_preview_leaves_nothing(admin_client, branch):
    source = await _export(admin_client, branch["id"])
    await _rename_everything()
    before = await _dump()
    report = await _import(admin_client, source, apply=False, mode="restore")
    assert not report["applied"] and report["updated"]["gas_volume_line"] == 3
    assert report["snapshot_id"] is None
    assert await _dump() == before


async def test_a_refused_import_leaves_nothing(admin_client, branch, mocker, caplog):
    source = await _export(admin_client, branch["id"])
    source["branch"]["name"] = "Нова назва"
    source["catalog"][0]["models"].append({
        "uid": str(uuid.uuid4()), "model_name": "НОВА", "type_dev": 77, "protocol_id": None})
    broken = copy.deepcopy(source)
    broken["enterprises"][0]["ref"]["line"] = 99
    broken["enterprises"][0]["ref"].pop("uid")
    before = await _dump()
    report = await _import(admin_client, broken)
    assert not report["applied"] and "немає лінії" in report["errors"][0]
    assert report["created"] == report["updated"] == {}
    assert await _dump() == before

    # The database itself refuses, in the middle of the writes; the log says
    # what happened without the values of the row.
    async def second_card(writer):
        for _ in range(2):
            writer.session.add(PollDevice(
                dpd_line_id=branch["dpd2"], device_password=CARD_PASSWORD))
        await writer.session.flush()

    mocker.patch("backend.services.config_transfer.writing.Writer._device_mappings",
                 second_card)
    caplog.set_level("DEBUG")
    resp = await admin_client.post(
        "/grmu_branch/config-import", params={"dry_run": False},
        files={"file": ("b.json", json.dumps(source).encode(), "application/json")})
    assert resp.status_code == 400
    assert await _dump() == before
    # Everything any logger was given, tracebacks included.
    formatter = logging.Formatter()
    said = "\n".join(formatter.format(record) for record in caplog.records)
    assert "UniqueViolation" in said and "uq_poll_device_dpd_line" in said
    for secret in (CARD_PASSWORD, WRITE_PASSWORD, "DETAIL", "INSERT INTO poll_device",
                   "already exists", "Traceback"):
        assert secret not in said and secret not in resp.text


# ─── Renames ──────────────────────────────────────────────────────────────────


class TestRenames:
    async def test_every_name_comes_back_by_uid(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        await _rename_everything()
        report = await _done(admin_client, source, mode="restore")
        assert report["created"] == report["removed"] == {}
        assert report["matched"]["enterprise"] == {"uid": 2}
        change = next(c for c in report["changes"] if c["entity"] == "dpd_line")
        assert change["fields"][0]["field"] == "name"
        assert change["fields"][0]["old"].startswith("Інша DpdLine")
        assert change["fields"][0]["new"] == change["label"]
        assert _same(await _export(admin_client, branch["id"]), source)

    async def test_every_name_comes_back_without_uids(self, admin_client, branch):
        """A version 1 file, or the first transfer between two servers."""
        source = await _export(admin_client, branch["id"])
        await _rename_everything()
        report = await _done(admin_client, _v1(source), mode="restore")
        assert report["created"] == {}
        assert report["matched"]["lumg"] == {"content": 2}
        assert report["matched"]["gas_volume_line"] == {"key": 3}
        assert report["matched"]["dpd_line"] == {"history": 2}
        assert report["matched"]["virtual_line"] == {"members": 2}
        assert report["matched"]["gas_route"] == {"members": 2}
        assert report["matched"]["enterprise"] == {"history": 2}
        assert _same(await _export(admin_client, branch["id"]), source)

    @pytest.mark.parametrize("model, column", [
        pair for pair in RENAMED if pair[0] is not GasVolumeCalc])
    async def test_swapped_names(self, admin_client, branch, model, column):
        source = await _export(admin_client, branch["id"])
        a, b = (await _all(model))[:2]
        old = getattr(a, column), getattr(b, column)
        await _set(model, a.id, **{column: "~"})
        await _set(model, b.id, **{column: old[0]})
        await _set(model, a.id, **{column: old[1]})
        report = await _done(admin_client, source)
        assert report["created"] == {}
        assert (getattr(await _get(model, a.id), column),
                getattr(await _get(model, b.id), column)) == old
        change = next(c for c in report["changes"] if c["id"] == a.id
                      and c["entity"] == model.__tablename__)
        assert (change["fields"][0]["old"], change["fields"][0]["new"]) == old[::-1]

    async def test_swapped_calculators_and_lines(self, admin_client, branch):
        """Addresses, names and line numbers: all unique inside their parent."""
        [calc] = await _add(GasVolumeCalc(
            lumg_id=branch["lumg2"], address=41, name="Обчислювач 41", c_time=7))
        [line] = await _add(Line(gas_volume_calc_id=branch["calc2"], line=2, name="Л", meter=False))
        source = await _export(admin_client, branch["id"])
        for model, first, second, values in (
            (GasVolumeCalc, branch["calc2"], calc,
             [{"address": 41, "name": "Обчислювач 41"}, {"address": 40, "name": "Обчислювач 40"}]),
            (Line, branch["line3"], line, [{"line": 2}, {"line": 1}]),
        ):
            await _set(model, first, **{k: -1 if k != "name" else "~" for k in values[0]})
            await _set(model, second, **values[1])
            await _set(model, first, **values[0])
        report = await _done(admin_client, source)
        assert report["created"] == {}
        assert _same(await _export(admin_client, branch["id"]), source)

    async def test_the_first_transfer_adopts_the_uids(self, admin_client, branch):
        """Two servers set up by hand alike: matched by keys once, by uid from
        then on, also by a file exported before the uids were adopted."""
        ours = await _export(admin_client, branch["id"])
        theirs = json.loads(json.dumps(ours))
        swap = {}

        def mint(value):
            if isinstance(value, dict):
                for k, v in value.items():
                    if k in ("uid", "lumg_uid") and v:
                        value[k] = swap.setdefault(v, str(uuid.uuid4()))
                    else:
                        mint(v)
            elif isinstance(value, list):
                for v in value:
                    mint(v)

        for section in ("lumgs", "dpd_lines", "virtual_lines", "gas_routes", "enterprises",
                        "poll_devices", "config_mappings", "device_mappings"):
            mint(theirs[section])
        report = await _done(admin_client, theirs)
        assert report["created"] == report["updated"] == {}
        assert _same(await _export(admin_client, branch["id"]), theirs)

        await _rename_everything()
        report = await _done(admin_client, ours)
        assert report["created"] == {}
        assert report["matched"]["gas_volume_line"] == {"alias": 3}
        assert (await _get(Line, branch["line3"])).name == "Лінія 3"


# ─── Conflicts ────────────────────────────────────────────────────────────────


def _blocking(report) -> list[dict]:
    assert not report["applied"] and report["created"] == report["updated"] == {}
    return [c for c in report["conflicts"] if c["blocking"]]


class TestConflicts:
    async def test_enterprise_by_corrector_against_name(self, admin_client, branch):
        """№2003 stands at another point here: a rename, or the corrector was
        moved? Both answers work, and neither is asked again."""
        source = await _export(admin_client, branch["id"])
        v1 = _v1(source)
        await _set(Enterprise, branch["mill"], enterprise_name="ТОВ Пекарня")
        [other] = await _add(Enterprise(branch_id=branch["id"], enterprise_name="ТОВ Млин"))
        before = await _dump()
        [conflict] = _blocking(await _import(admin_client, v1))
        assert conflict["entity"] == "enterprise" and conflict["reason"] == "contradiction"
        assert {c["id"]: c["matched_by"] for c in conflict["candidates"]} == {
            branch["mill"]: "history", other: "name"}
        assert await _dump() == before

        report = await _done(
            admin_client, v1, decisions={conflict["key"]: {"use": branch["mill"]}})
        assert "enterprise" not in report["created"]
        assert report["matched"]["enterprise"]["decision"] == 1
        assert (await _get(Enterprise, branch["mill"])).enterprise_name == "ТОВ Млин"

    async def test_create_new_is_a_decision_too(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        mill = _section(source, "enterprises", "ТОВ Млин")
        mill["uid"] = str(uuid.uuid4())
        mill["devices"][0]["ser_num"] = 7777
        source["poll_devices"] = []
        await _add(Enterprise(branch_id=branch["id"], enterprise_name="ТОВ Млин"))
        [conflict] = _blocking(await _import(admin_client, source))
        assert conflict["reason"] == "ambiguous" and len(conflict["candidates"]) == 2
        assert conflict["key"] == f"enterprise:{mill['uid']}"

        report = await _done(admin_client, source, decisions={conflict["key"]: {"create": True}})
        assert report["created"]["enterprise"] == 1
        # Remembered with the uid: the same file asks nothing the second time.
        again = await _done(admin_client, source)
        assert again["created"] == {} and again["conflicts"] == []

    async def test_a_decision_is_remembered_by_uid(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        mill = _section(source, "enterprises", "ТОВ Млин")
        mill["uid"] = str(uuid.uuid4())
        mill["devices"][0]["ser_num"] = 7777
        source["poll_devices"] = []
        [twin] = await _add(Enterprise(branch_id=branch["id"], enterprise_name="ТОВ Млин"))
        [conflict] = _blocking(await _import(admin_client, source))
        await _done(admin_client, source, decisions={conflict["key"]: {"use": twin}})
        assert str((await _get(Enterprise, twin)).export_uid) == mill["uid"]
        assert (await _done(admin_client, source))["matched"]["enterprise"] == {"uid": 2}

    async def test_lumg_by_name_against_contents(self, admin_client, branch):
        v1 = _v1(await _export(admin_client, branch["id"]))
        lumgs = await _all(Lumg)
        await _set(Lumg, lumgs[0].id, name="~")
        await _set(Lumg, lumgs[1].id, name="ЛУМГ-1")
        await _set(Lumg, lumgs[0].id, name="ЛУМГ-2")
        conflicts = _blocking(await _import(admin_client, v1))
        assert {c["entity"] for c in conflicts} == {"lumg"} and len(conflicts) == 2
        right = {c["key"]: {"use": next(x["id"] for x in c["candidates"]
                                        if x["matched_by"] == "content")} for c in conflicts}
        report = await _done(admin_client, v1, decisions=right)
        assert report["created"] == {}
        assert (await _get(Lumg, lumgs[0].id)).name == "ЛУМГ-1"

    async def test_similar_lumg_is_asked_about(self, admin_client, branch):
        """A third of the calculators in common: too little to decide."""
        v1 = _v1(await _export(admin_client, branch["id"]))
        lumg = _section(v1, "lumgs", "ЛУМГ-2")
        lumg["name"], lumg["eis_codes"] = "ЛУМГ-Новий", []
        for n in (50, 51):
            lumg["calcs"].append({"address": n, "name": f"О{n}", "c_time": 7, "type_id": None,
                                  "lines": []})
        for n in (60, 61):
            await _add(GasVolumeCalc(
                lumg_id=branch["lumg2"], address=n, name=f"О{n}", c_time=7))
        v1["virtual_lines"] = v1["gas_routes"] = []
        [conflict] = _blocking(await _import(admin_client, v1))
        assert conflict["reason"] == "ambiguous"
        assert [c["id"] for c in conflict["candidates"]] == [branch["lumg2"]]
        report = await _done(admin_client, v1, decisions={conflict["key"]: {"create": True}})
        assert report["created"]["lumg"] == 1

    async def test_calculator_address_held_by_another(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        await _set(GasVolumeCalc, branch["calc2"], address=41, name="Перейменований")
        [other] = await _add(GasVolumeCalc(
            lumg_id=branch["lumg2"], address=40, name="Інший", c_time=7))
        [conflict] = _blocking(await _import(admin_client, source))
        assert conflict["entity"] == "gas_volume_calc" and not conflict["can_create"]
        assert {c["id"] for c in conflict["candidates"]} == {branch["calc2"], other}
        # The lines of the file then belong under the chosen one.
        report = await _done(admin_client, source, decisions={conflict["key"]: {"use": other}})
        assert report["created"].get("gas_volume_calc") is None
        assert (await _get(Line, branch["line3"])).gas_volume_calc_id == other

    async def test_a_changed_line_number(self, admin_client, branch):
        v1 = _v1(await _export(admin_client, branch["id"]))
        await _set(Line, branch["line3"], line=5)
        [conflict] = _blocking(await _import(admin_client, v1))
        assert conflict["entity"] == "gas_volume_line"
        assert [c["id"] for c in conflict["candidates"]] == [branch["line3"]]
        await _done(admin_client, v1, decisions={conflict["key"]: {"use": branch["line3"]}})
        assert (await _get(Line, branch["line3"])).line == 1

    @pytest.mark.parametrize("model, column, section", [
        (VirtualLine, "name", "virtual_lines"), (GasRoute, "number", "gas_routes")])
    async def test_group_by_name_against_members(
        self, admin_client, branch, model, column, section
    ):
        v1 = _v1(await _export(admin_client, branch["id"]))
        a, b = await _all(model)
        old = getattr(a, column), getattr(b, column)
        await _set(model, a.id, **{column: "~"})
        await _set(model, b.id, **{column: old[0]})
        await _set(model, a.id, **{column: old[1]})
        conflicts = _blocking(await _import(admin_client, v1))
        assert {c["entity"] for c in conflicts} == {model.__tablename__}
        right = {c["key"]: {"use": next(x["id"] for x in c["candidates"]
                                        if x["matched_by"] == "members")} for c in conflicts}
        assert (await _done(admin_client, v1, decisions=right))["created"] == {}
        assert getattr(await _get(model, a.id), column) == old[0]

    async def test_dpd_line_name_held_by_another(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        await _set(DpdLine, branch["dpd2"], name="ДПД-Північ")
        [other] = await _add(DpdLine(branch_id=branch["id"], name="ДПД-Захід"))
        [conflict] = _blocking(await _import(admin_client, source))
        assert {c["id"] for c in conflict["candidates"]} == {branch["dpd2"], other}
        # The name is taken, so choosing the first one cannot work as it is.
        report = await _import(
            admin_client, source, decisions={conflict["key"]: {"use": branch["dpd2"]}})
        assert any("Спершу перейменуйте" in e for e in report["errors"])
        await _done(admin_client, source, decisions={conflict["key"]: {"use": other}})

    async def test_a_uid_held_in_another_branch(self, admin_client, branch):
        """Two branches of one server: the rows keep separate uids, and the
        second import still recognises them."""
        source = _own_correctors(await _export(admin_client, branch["id"]))
        source["branch"].update(uid=str(uuid.uuid4()), name="Друга")
        report = await _done(admin_client, source)
        taken = {c["entity"] for c in report["conflicts"]}
        assert {c["reason"] for c in report["conflicts"]} == {"uid_taken"}
        assert "enterprise" in taken and not any(c["blocking"] for c in report["conflicts"])
        again = await _done(admin_client, source)
        assert again["created"] == {} and again["conflicts"] == []
        assert again["matched"]["enterprise"] == {"alias": 2}

    async def test_a_database_copied_for_another_branch(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        await _wipe()
        [copied] = await _add(GrmuBranch(
            name="Інша філія", export_uid=uuid.UUID(source["branch"]["uid"])))
        [lumg] = await _add(Lumg(name="Чужий ЛУМГ", branch_id=copied))
        await _add(*(Enterprise(branch_id=copied, enterprise_name=f"Чуже {n}")
                     for n in range(5)))
        [conflict] = _blocking(await _import(admin_client, source))
        assert (conflict["entity"], conflict["reason"]) == ("grmu_branch", "branch_mismatch")
        report = await _done(admin_client, source, decisions={conflict["key"]: {"create": True}})
        assert report["created"]["grmu_branch"] == 1
        assert (await _get(Lumg, lumg)).branch_id == copied
        assert str((await _get(GrmuBranch, copied)).export_uid) != source["branch"]["uid"]

    async def test_a_decision_naming_a_foreign_row(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        [foreign] = await _add(GrmuBranch(name="Друга"))
        [point] = await _add(Enterprise(branch_id=foreign, enterprise_name="Чуже"))
        mill = _section(source, "enterprises", "ТОВ Млин")
        report = await _import(
            admin_client, source, decisions={f"enterprise:{mill['uid']}": {"use": point}})
        assert any("не належить цій філії" in e for e in report["errors"])

    @pytest.mark.parametrize("bad", [
        [1], {"k": 1}, {"k": {}}, {"k": {"use": "1"}}, {"k": {"use": 1, "create": True}}])
    async def test_malformed_decisions(self, admin_client, branch, bad):
        resp = await admin_client.post(
            "/grmu_branch/config-import", data={"decisions": json.dumps(bad)},
            files={"file": ("b.json", b"{}", "application/json")})
        assert resp.status_code == 400


    async def test_malformed_lumg_map(self, admin_client, branch):
        resp = await admin_client.post(
            "/grmu_branch/config-import", data={"lumg_map": json.dumps({"ЛУМГ-1": "abc"})},
            files={"file": ("b.json", b"{}", "application/json")})
        assert resp.status_code == 400


# ─── Corrector catalogue ──────────────────────────────────────────────────────


class TestCatalogue:
    async def _foreign(self, client, branch, **model) -> dict:
        """The branch's file with ВЕГА-1.01 under another server's uid."""
        source = await _export(client, branch["id"])
        entry = next(m for m in source["catalog"][0]["models"]
                     if m["model_name"] == "ВЕГА-1.01")
        old, new = entry["uid"], str(uuid.uuid4())
        source = json.loads(json.dumps(source).replace(old, new))
        entry = next(m for m in source["catalog"][0]["models"] if m["uid"] == new)
        entry.update(model)
        for item in source["dpd_lines"] + source["enterprises"]:
            for dev in item["devices"]:
                if dev["model_uid"] == new:
                    dev.update(model)
        for card in source["poll_devices"]:
            for dev in (card["target"], *card["target"].get("devices", [])):
                if dev.get("model_uid") == new or (
                        dev.get("type_dev") == 1 and "model_name" not in dev):
                    dev.update({k: v for k, v in model.items() if k in dev})
        return source

    async def test_matched_by_name_and_codes_is_an_alias(self, admin_client, branch):
        source = await self._foreign(admin_client, branch, model_name="BЕГА-1.01")  # Latin B
        uid = (await _get(CorectorType, branch["ct"])).export_uid
        report = await _done(admin_client, source)
        assert report["created"] == {}
        here = await _get(CorectorType, branch["ct"])
        assert (here.export_uid, here.model_name) == (uid, "ВЕГА-1.01")
        assert (await _done(admin_client, source))["matched"]["corector_type"]["alias"] == 1

    @pytest.mark.parametrize("here", ["nothing", "one of them"])
    async def test_two_models_sharing_the_codes(self, admin_client, branch, here):
        """The Дніпро catalogue has such a pair, one spelled with a space."""
        model = await _get(CorectorType, branch["ct"])
        [twin] = await _add(CorectorType(
            manufacturer_id=model.manufacturer_id, model_name=" ВЕГА-1.01", type_dev=1))
        await _set(DpdDevice, branch["device2003"], corector_type_id=twin)
        source = await _export(admin_client, branch["id"])
        await _wipe()
        if here == "one of them":
            [maker] = await _add(Manufacturer(
                short_name="РадмирТех", full_name="РадмирТех ТОВ", mf_dev=16))
            await _add(CorectorType(manufacturer_id=maker, model_name="ВЕГА-1.01", type_dev=1))
        report = await _done(admin_client, source)
        assert not [c for c in report["conflicts"] if c["blocking"]]
        assert sorted(c.model_name for c in await _all(CorectorType)) == [
            " ВЕГА-1.01", "ВЕГА-1.01", "ВЕГА-2"]
        copied = await _export(admin_client, (await _all(GrmuBranch))[0].id)
        assert _section(copied, "enterprises", "ТОВ Млин")["devices"][0][
            "model_name"] == " ВЕГА-1.01"
        assert (await _done(admin_client, source, mode="restore"))["changes"] == []

    async def test_same_codes_under_another_name(self, admin_client, branch):
        source = await self._foreign(admin_client, branch, model_name="КПЛГ-9")
        [conflict] = _blocking(await _import(admin_client, source))
        assert (conflict["entity"], conflict["candidates"][0]["id"]) == (
            "corector_type", branch["ct"])
        await _done(admin_client, source, decisions={conflict["key"]: {"use": branch["ct"]}})
        assert (await _get(CorectorType, branch["ct"])).model_name == "ВЕГА-1.01"
        assert (await _done(admin_client, source))["conflicts"] == []

    async def test_same_name_under_other_codes(self, admin_client, branch):
        source = await self._foreign(admin_client, branch, type_dev=9)
        [conflict] = _blocking(await _import(admin_client, source))
        assert conflict["candidates"][0]["matched_by"] == "name" and not conflict["can_create"]

    async def test_a_manufacturer_under_another_name(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        text_ = json.dumps(source, ensure_ascii=False)
        for entry in (source["catalog"][0], *source["catalog"][0]["models"]):
            text_ = text_.replace(entry["uid"], str(uuid.uuid4()))
        source = json.loads(text_)
        source["catalog"][0].update(short_name="Інший завод", full_name="Інший завод ТОВ")
        [conflict] = _blocking(await _import(admin_client, source))
        assert conflict["entity"] == "manufacturer" and not conflict["can_create"]
        [maker] = await _all(Manufacturer)
        report = await _done(
            admin_client, source, decisions={conflict["key"]: {"use": maker.id}})
        assert report["created"] == {} and len(await _all(Manufacturer)) == 1

    async def test_created_entries_survive_a_restart(self, admin_client, branch):
        """What a container runs on every start, against the repository's own
        device_catalog.json, twice."""
        from backend.db.preload_db.preload_device_catalog import preload

        source = await _export(admin_client, branch["id"])
        source["catalog"][0].update(short_name="Власний завод", full_name="Власний завод ТОВ",
                                    mf_dev=901)
        text_ = json.dumps(source, ensure_ascii=False).replace('"mf_dev": 16', '"mf_dev": 901')
        await _wipe()
        report = await _done(admin_client, json.loads(text_))
        assert report["created"]["manufacturer"] == 1
        assert {"entity": "corector_type", "label": "Власний завод ВЕГА-2"} in report[
            "created_rows"]
        mine = [(m.id, m.export_uid, m.short_name) for m in await _all(Manufacturer)]
        models = [(c.id, c.export_uid, c.model_name, c.type_dev) for c in await _all(CorectorType)]
        for _ in range(2):
            async with async_session_factory() as session:
                await preload(session)
        assert [(m.id, m.export_uid, m.short_name) for m in await _all(Manufacturer)][:1] == mine
        assert [(c.id, c.export_uid, c.model_name, c.type_dev)
                for c in await _all(CorectorType)][:2] == models
        assert (await _import(admin_client, json.loads(text_), apply=False))["created"] == {}

    async def test_a_version_1_model_is_created_under_a_known_code(self, admin_client, branch):
        v1 = _v1(await _export(admin_client, branch["id"]))
        _section(v1, "enterprises", "ТОВ Млин")["devices"][0].update(
            model_name="ВЕГА-3", type_dev=33)
        report = await _done(admin_client, v1)
        assert report["created"]["corector_type"] == 1


# ─── Modes ────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def drifted(admin_client, branch) -> dict:
    """The file, and since then extra members and history entries here."""
    source = await _export(admin_client, branch["id"])
    async with async_session_factory() as session:
        ring = (await session.execute(
            select(VirtualLine).where(VirtualLine.name == "Кільце-1"))).scalars().one()
        route = (await session.execute(
            select(GasRoute).where(GasRoute.number == "007"))).scalars().one()
        [empty, archived] = [DpdDevice(ser_num=n, corector_type_id=branch["ct"], ch_num=0)
                             for n in (8001, 8002)]
        line = Line(gas_volume_calc_id=branch["calc2"], line=7, name="Нова тут", meter=False)
        for row in (empty, archived, line):
            session.add(row)
        await session.flush()
        for row in (
            VirtualLineMember(virtual_line_id=ring.id, line_id=branch["line3"], sort_order=5),
            GasRouteMember(route_id=route.id, line_id=line.id, sort_order=5),
            DpdLineDevice(dpd_line_id=branch["dpd2"], ser_num=8003, ch_num=0,
                          corector_type_id=branch["ct"], installed_from=datetime(2026, 1, 1)),
            EnterpriseDevice(enterprise_id=branch["mill"], device_id=empty.id,
                             installed_from=datetime(2026, 2, 1)),
            EnterpriseDevice(enterprise_id=branch["factory"], device_id=archived.id,
                             installed_from=datetime(2026, 2, 1)),
            DpdHourlyArchive(device_id=archived.id, stamp=datetime(2026, 2, 3, 5)),
        ):
            session.add(row)
        await session.commit()
        return {**branch, "source": source, "new_line": line.id}


class TestModes:
    async def test_update_removes_nothing(self, admin_client, drifted):
        before = {m: len(await _all(m)) for m in (
            VirtualLineMember, GasRouteMember, DpdLineDevice, EnterpriseDevice)}
        report = await _done(admin_client, drifted["source"])
        assert report["removed"] == {} and report["created"] == {}
        assert {m: len(await _all(m)) for m in before} == before
        for table in ("virtual_line_member", "gas_route_member", "dpd_line_device",
                      "enterprise_device", "gas_volume_line"):
            assert report["local_only"][table], table

    async def test_restore_is_exact_but_keeps_what_shows_an_archive(
        self, admin_client, drifted
    ):
        report = await _done(admin_client, drifted["source"], mode="restore")
        assert report["removed"] == {
            "virtual_line_member": 1, "gas_route_member": 1, "dpd_line_device": 1,
            "enterprise_device": 1}
        [kept] = report["local_only"]["enterprise_device"]
        assert "№8002" in kept
        assert len(await _all(DpdHourlyArchive)) == 1
        # A line that is only here stays, whatever the mode.
        assert await _get(Line, drifted["new_line"]) is not None
        assert report["local_only"]["gas_volume_line"] == ["Нова тут"]

    async def test_an_entry_goes_when_the_archive_is_shown_elsewhere(
        self, admin_client, drifted
    ):
        """The same corrector, entered at the wrong point and at the right one."""
        async with async_session_factory() as session:
            device = (await session.execute(
                select(DpdDevice.id).where(DpdDevice.ser_num == 8002))).scalar_one()
        [other] = await _add(GrmuBranch(name="Друга"))
        [point] = await _add(Enterprise(branch_id=other, enterprise_name="Справжня точка"))
        await _add(EnterpriseDevice(enterprise_id=point, device_id=device,
                                    installed_from=datetime(2026, 1, 1)))
        report = await _done(admin_client, drifted["source"], mode="restore")
        assert report["removed"]["enterprise_device"] == 2

    async def test_daily_rows_count_as_well(self, admin_client, drifted):
        async with async_session_factory() as session:
            device = (await session.execute(
                select(DpdDevice.id).where(DpdDevice.ser_num == 8001))).scalar_one()
        await _add(DpdDailyArchive(device_id=device, day=date(2026, 2, 1)))
        report = await _done(admin_client, drifted["source"], mode="restore")
        assert len(report["local_only"]["enterprise_device"]) == 2

    async def test_switches_stay_local(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        await _set(PollDevice, branch["card"], auto_poll=False, enabled=False, phone=None)
        [path] = await _all(BranchDataPath)
        await _set(BranchDataPath, path.id, active=False, path="інший")
        for mode in ("update", "restore"):
            await _done(admin_client, source, mode=mode)
            card = await _get(PollDevice, branch["card"])
            assert (card.auto_poll, card.enabled, card.phone) == (False, False, "+380501112233")
            path = await _get(BranchDataPath, path.id)
            assert (path.active, path.path) == (False, r"\\ask\share")

    async def test_an_unknown_mode(self, admin_client, branch):
        resp = await admin_client.post(
            "/grmu_branch/config-import", params={"mode": "wipe"},
            files={"file": ("b.json", b"{}", "application/json")})
        assert resp.status_code == 422


# ─── Secrets ──────────────────────────────────────────────────────────────────


class TestSecrets:
    async def test_withheld_passwords_stay_local(self, admin_client, branch):
        source = await _export(admin_client, branch["id"], include_secrets=False)
        said = json.dumps(source)
        assert source["includes_secrets"] is False
        assert not any(s in said for s in ("password", CARD_PASSWORD, WRITE_PASSWORD))
        await _set(PollDevice, branch["card"], phone=None)
        await _done(admin_client, source, mode="restore")
        card = await _get(PollDevice, branch["card"])
        assert (card.phone, card.device_password, card.write_password) == (
            "+380501112233", CARD_PASSWORD, WRITE_PASSWORD)

        await _wipe()
        report = await _done(admin_client, source)
        assert any("без паролів" in w for w in report["warnings"])

    async def test_the_report_says_that_not_what(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        await _set(PollDevice, branch["card"], device_password="55")
        [cred] = await _all(GrmuBranchDpdCredential)
        await _set(GrmuBranchDpdCredential, cred.id, password="старий")
        report = await _done(admin_client, source)
        fields = [f for c in report["changes"] for f in c["fields"]]
        assert fields == [
            {"field": "password", "secret": True, "old": None, "new": None},
            {"field": "device_password", "secret": True, "old": None, "new": None}]


# ─── Undo ─────────────────────────────────────────────────────────────────────

#: Not configuration of the branch: the snapshots themselves.
JOURNAL = ("branch_config_snapshot",)


def _other_server(source: dict) -> dict:
    """A file that changes or adds something in every section."""
    file = copy.deepcopy(source)
    file["branch"].update(short_name="X", active=False)
    file["branch"]["data_path"]["path"] = "новий"
    file["branch"]["dpd_credential"].update(username="u2", password="p2")
    lumg = _section(file, "lumgs", "ЛУМГ-2")
    lumg.update(name="ЛУМГ-Б", data_path={"path": "шлях", "active": True},
                eis_codes=["EIS-9", "EIS-10"])
    lumg["calcs"][0]["lines"][0].update(name="Інша", meter=True)
    lumg["calcs"].append({"uid": str(uuid.uuid4()), "address": 77, "name": "О77", "c_time": 7,
                          "type_id": 33, "lines": [{"uid": str(uuid.uuid4()), "line": 1,
                                                    "name": "Нова", "meter": False}]})
    for section in ("dpd_lines", "virtual_lines", "config_mappings"):
        for item in file[section]:
            if item.get("lumg") == "ЛУМГ-2":
                item["lumg"] = "ЛУМГ-Б"
    dpd = _section(file, "dpd_lines", "ДПД-Захід")
    dpd.update(active=False, description="змінено", pressure_unit="МПа")
    dpd["devices"][0]["ser_num"] = 1099
    file["dpd_lines"].append({**copy.deepcopy(dpd), "uid": str(uuid.uuid4()), "name": "ДПД-Нова"})
    _section(file, "virtual_lines", "Кільце-2").update(active=False, members=[])
    route = _section(file, "gas_routes", "007", "number")
    _section(file, "gas_routes", "008", "number")["members"].append(route["members"].pop())
    mill = _section(file, "enterprises", "ТОВ Млин")
    mill.update(name="ТОВ Млин-2", active=False,
                ref={"kind": "dpd", "name": "ДПД-Нова"})
    mill["devices"].append({**mill["devices"][0], "ser_num": 2050,
                            "installed_from": "2025-01-01T07:00:00"})
    new = {**copy.deepcopy(mill), "uid": str(uuid.uuid4()), "name": "ТОВ Нове", "ref": None}
    new["devices"] = [{**mill["devices"][0], "ser_num": 2060}]
    file["enterprises"].append(new)
    card = next(c for c in file["poll_devices"] if c["target"]["kind"] == "enterprise")
    card.update(phone="+380999999999", device_password="1", write_password="2")
    file["poll_devices"].append({**copy.deepcopy(card), "target": {
        "kind": "enterprise", "uid": new["uid"], "name": "ТОВ Нове", "devices": []}})
    file["config_mappings"].append({"gis_name": "GIS-2", "lumg": "ЛУМГ-1"})
    return file


class TestUndo:
    async def test_everything_comes_back(self, admin_client, branch):
        """Every column of every table but the snapshots', passwords, switches,
        uids and aliases included; then the undo itself is undone."""
        file = _other_server(await _export(admin_client, branch["id"]))
        before = await _dump(*JOURNAL)
        report = await _done(admin_client, file, mode="restore")
        for table in ("enterprise", "dpd_line", "gas_volume_calc", "poll_device", "lumg_eis_code"):
            assert report["created"][table] == 1, table
        after = await _export(admin_client, branch["id"])

        listed = (await admin_client.get(f"/grmu_branch/{branch['id']}/config-snapshots")).json()
        assert [s["id"] for s in listed] == [report["snapshot_id"]]
        assert listed[0]["created_by"] == ADMIN_USERNAME and "bundle" not in listed[0]

        changed = await _dump()
        preview = await _undo(admin_client, branch["id"], report["snapshot_id"], apply=False)
        assert preview["mode"] == "undo" and not preview["applied"]
        assert await _dump() == changed

        undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert undone["applied"], (undone["errors"], undone["conflicts"])
        assert undone["removed"]["enterprise"] == 1
        assert await _dump(*JOURNAL) == before

        redone = await _undo(admin_client, branch["id"], undone["snapshot_id"])
        assert redone["applied"], (redone["errors"], redone["conflicts"])
        assert _same(await _export(admin_client, branch["id"]), after)

    async def test_adopted_uids_and_decisions_are_forgotten(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        mill = _section(source, "enterprises", "ТОВ Млин")
        mill["uid"] = str(uuid.uuid4())
        mill["devices"][0]["ser_num"] = 7777
        source["poll_devices"] = []
        [twin] = await _add(Enterprise(branch_id=branch["id"], enterprise_name="ТОВ Млин"))
        before = await _dump(*JOURNAL)
        [conflict] = _blocking(await _import(admin_client, source))
        report = await _done(admin_client, source, decisions={conflict["key"]: {"use": twin}})
        assert await _all(ConfigUidAlias)
        assert (await _undo(admin_client, branch["id"], report["snapshot_id"]))["applied"]
        assert await _dump(*JOURNAL) == before
        # The wrong answer is not remembered: the question is asked again.
        assert _blocking(await _import(admin_client, source))

    async def test_swapped_back(self, admin_client, branch):
        a, b = await _all(DpdLine)
        source = await _export(admin_client, branch["id"])
        one, two = source["dpd_lines"]
        one["name"], two["name"] = two["name"], one["name"]
        for section in ("virtual_lines", "enterprises", "poll_devices"):
            for item in source[section]:
                for ref in [item.get("ref"), item.get("target"),
                            *(m["ref"] for m in item.get("members", []))]:
                    if ref and ref["kind"] == "dpd":
                        ref["name"] = next(d["name"] for d in source["dpd_lines"]
                                           if d["uid"] == ref["uid"])
        report = await _done(admin_client, source)
        assert (await _get(DpdLine, a.id)).name == b.name
        await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert [d.name for d in await _all(DpdLine)] == [a.name, b.name]

    async def test_created_rows_with_an_archive_stay(self, admin_client, branch):
        file = _other_server(await _export(admin_client, branch["id"]))
        report = await _done(admin_client, file)
        [line] = await _all(Line, Line.name == "Нова")
        [device] = await _all(DpdDevice, DpdDevice.ser_num == 2060)
        [new] = await _all(Enterprise, Enterprise.enterprise_name == "ТОВ Нове")
        [card] = await _all(PollDevice, PollDevice.enterprise_id == new.id)
        await _add(
            HourlyArchive(period=datetime(2026, 1, 1, 5), volume=1.0, w_volume_dp=0.0,
                          pressure=5.0, temperature=20.0, density=0.7, line_id=line.id),
            DpdHourlyArchive(device_id=device.id, stamp=datetime(2026, 1, 1, 5)))
        await _set(PollDevice, card.id, last_attempt_at=datetime(2026, 1, 1))
        undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert undone["applied"]
        assert undone["local_only"]["gas_volume_line"] == ["Нова"]
        assert undone["local_only"]["gas_volume_calc"] == ["ЛУМГ-2 / 77"]
        assert undone["local_only"]["enterprise"] == ["ТОВ Нове (№2060 ВЕГА-1.01 кан.0)"]
        assert any("залишено" in w for w in undone["warnings"])
        assert len(await _all(HourlyArchive)) == len(await _all(DpdHourlyArchive)) == 1
        assert "enterprise" not in undone["removed"] and undone["removed"]["dpd_line"] == 1

    async def test_a_name_taken_by_a_created_row_goes_back(self, admin_client, branch):
        """The file renamed Кільце-2 and put a new ring under that name."""
        file = await _export(admin_client, branch["id"])
        ring = _section(file, "virtual_lines", "Кільце-2")
        file["virtual_lines"].append({**copy.deepcopy(ring), "uid": str(uuid.uuid4())})
        ring["name"] = "Кільце-Б"
        report = await _done(admin_client, file)
        undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert undone["applied"]
        assert [r.name for r in await _all(VirtualLine)] == ["Кільце-1", "Кільце-2"]
        assert undone["removed_rows"] == [{"entity": "virtual_line", "label": "Кільце-2"}]

    async def test_rows_entered_by_hand_stay(self, admin_client, branch):
        report = await _done(admin_client, await _export(admin_client, branch["id"]))
        [point] = await _add(Enterprise(branch_id=branch["id"], enterprise_name="Вручну"))
        undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert undone["applied"] and undone["removed"] == {}
        assert await _get(Enterprise, point) is not None
        assert undone["local_only"]["enterprise"] == ["Вручну (без коректорів)"]

    async def test_a_row_deleted_since_is_created_again(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        report = await _done(admin_client, source)
        async with async_session_factory() as session:
            await session.execute(delete(Enterprise).where(Enterprise.id == branch["factory"]))
            await session.commit()
        undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert undone["created"]["enterprise"] == 1 and undone["created"]["poll_device"] == 1
        assert _same(await _export(admin_client, branch["id"]), source)

    async def test_back_over_several_imports(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        before = await _dump(*JOURNAL)
        first = await _done(admin_client, _other_server(source))
        later = await _export(admin_client, branch["id"])
        later["virtual_lines"].append({
            "uid": str(uuid.uuid4()), "name": "Ще одне", "lumg": None, "members": []})
        await _done(admin_client, later)
        assert (await _undo(admin_client, branch["id"], first["snapshot_id"]))["applied"]
        assert await _dump(*JOURNAL) == before

    async def test_the_newest_ten_are_kept(self, admin_client, branch):
        source = await _export(admin_client, branch["id"])
        ids = [(await _done(admin_client, source))["snapshot_id"] for _ in range(12)]
        assert [s.id for s in await _all(BranchConfigSnapshot)] == ids[-10:]

    async def test_a_snapshot_of_another_branch(self, admin_client, branch):
        report = await _done(admin_client, await _export(admin_client, branch["id"]))
        [other] = await _add(GrmuBranch(name="Друга"))
        for branch_id, snapshot_id in ((other, report["snapshot_id"]), (branch["id"], 999999)):
            resp = await admin_client.post(
                f"/grmu_branch/{branch_id}/config-snapshots/{snapshot_id}/apply")
            assert resp.status_code == 404


# ─── Access, concurrency, side effects ────────────────────────────────────────


async def test_a_second_import_gets_409(admin_client, branch):
    from backend.services.branch_config_transfer import _IMPORT_LOCK
    report = await _done(admin_client, await _export(admin_client, branch["id"]))
    async with async_session_factory() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _IMPORT_LOCK})
        for resp in (
            await admin_client.post("/grmu_branch/config-import", files={
                "file": ("b.json", b"{}", "application/json")}),
            await admin_client.post(f"/grmu_branch/{branch['id']}/config-snapshots/"
                                    f"{report['snapshot_id']}/apply"),
        ):
            assert resp.status_code == 409
        await holder.rollback()
    await _done(admin_client, await _export(admin_client, branch["id"]))


async def test_admin_only(viewer_client, anon_client, rich_branch):  # noqa: F811
    base = f"/grmu_branch/{rich_branch['branch']}/config-snapshots"
    for client, code in ((viewer_client, 403), (anon_client, 401)):
        assert (await client.get(base)).status_code == code
        assert (await client.post(f"{base}/1/apply")).status_code == code
        assert (await client.post("/grmu_branch/config-import")).status_code == code
    from backend.api.main import _ADMIN_PATH_MARKERS
    assert "config-snapshots" in _ADMIN_PATH_MARKERS


async def test_an_import_asks_nobody_for_data(admin_client, branch, mocker):
    """No DPD client is built and no card is left waiting for an agent."""
    dpd = mocker.patch("backend.services.dpd_client.DPDClient.__init__",
                       side_effect=AssertionError("ДПД asked"))
    source = await _export(admin_client, branch["id"])
    await _wipe()
    await _done(admin_client, source)
    dpd.assert_not_called()
    async with async_session_factory() as session:
        waiting = (await session.execute(select(func.count()).select_from(PollDevice).where(
            PollDevice.auto_poll.is_(True) | PollDevice.manual_requested_at.isnot(None)
            | PollDevice.polling_agent_id.isnot(None)))).scalar_one()
    assert waiting == 0
