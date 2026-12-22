"""Configuration transfer: what is checked around the writes — cards of other
branches, histories, broken files, a lost connection, an outdated preview."""

import asyncio
import copy
import json
import time
import uuid
from datetime import date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.engine import async_session_factory
from backend.db.models import HourlyArchive
from backend.db.models.config_transfer_model import BranchConfigSnapshot
from backend.db.models.dpd_cache_model import DpdDailyArchive, DpdHourlyArchive
from backend.db.models.dpd_line_model import DpdLine
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.grmu_branch_model import GrmuBranch
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg
from backend.db.models.polling_model import PollDevice
from tests.integration.test_branch_config_transfer import (  # noqa: F401 (fixture)
    _export, _own_correctors, rich_branch,
)
from tests.integration.test_config_transfer import (  # noqa: F401 (fixture)
    JOURNAL, _add, _all, _blocking, _done, _dump, _get, _import, _other_server, _section,
    _set, _undo, _v1, branch,
)


def _file(bundle) -> dict:
    return {"file": ("b.json", json.dumps(bundle).encode(), "application/json")}


async def _apply(client, bundle, **data):
    """The raw answer, for what is not a report."""
    return await client.post("/grmu_branch/config-import", params={"dry_run": False},
                             files=_file(bundle), data=data)


# ─── Cards ────────────────────────────────────────────────────────────────────


async def _move_away(branch, ends) -> int:  # noqa: F811
    """№2003 leaves for another branch, where its card is set up anew."""
    [other] = await _add(GrmuBranch(name="Друга"))
    [point] = await _add(Enterprise(branch_id=other, enterprise_name="Чужа точка"))
    [link] = await _all(EnterpriseDevice, EnterpriseDevice.enterprise_id == branch["mill"])
    await _set(EnterpriseDevice, link.id, removed_at=ends)
    await _add(EnterpriseDevice(enterprise_id=point, device_id=branch["device2003"],
                                installed_from=ends))
    [card] = await _all(PollDevice, PollDevice.dpd_device_id == branch["device2003"])
    await _set(PollDevice, card.id, phone="+380000000000", note="друга філія")
    return card.id


async def test_the_card_of_a_corrector_that_left_is_not_ours(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    first = await _done(admin_client, source)
    _section(source, "enterprises", "ТОВ Млин")["devices"][0]["removed_at"] = (
        "2025-06-01T00:00:00")
    card_id = await _move_away(branch, datetime(2025, 6, 1))
    card = await _get(PollDevice, card_id)

    report = await _done(admin_client, source)
    [notice] = report["conflicts"]
    assert (notice["reason"], notice["blocking"]) == ("card_elsewhere", False)
    assert "№2003" in notice["message"]
    # Undo would put the corrector back at two points: refused, card untouched.
    undone = await _undo(admin_client, branch["id"], first["snapshot_id"])
    assert "двома точками" in undone["errors"][0]
    assert (await _get(PollDevice, card_id)).model_dump() == card.model_dump()

    # Nor is one created for it there.
    async with async_session_factory() as session:
        await session.delete(await session.get(PollDevice, card_id))
        await session.commit()
    assert "poll_device" not in (await _done(admin_client, source))["created"]


# ─── Histories ────────────────────────────────────────────────────────────────


class TestHistories:
    async def test_one_corrector_at_two_points_is_refused(self, admin_client, branch):  # noqa: F811
        """The file has it here still; it was moved to another branch since."""
        source = await _export(admin_client, branch["id"])
        source["poll_devices"] = []
        await _move_away(branch, datetime(2025, 6, 1))
        before = await _dump()
        report = await _import(admin_client, source)
        [error] = report["errors"]
        assert not report["applied"]
        assert all(s in error for s in ("№2003", "ТОВ Млин", "Чужа точка", "дату зняття"))
        assert await _dump() == before

    async def test_inside_the_file_as_well(self, admin_client, branch):  # noqa: F811
        source = await _export(admin_client, branch["id"])
        twin = copy.deepcopy(_section(source, "enterprises", "ТОВ Млин"))
        twin.update(uid=str(uuid.uuid4()), name="ТОВ Двійник")
        twin["devices"][0]["installed_from"] = "2025-01-01T00:00:00"
        source["enterprises"].append(twin)
        report = await _done(admin_client, source)
        assert any("«ТОВ Млин» і «ТОВ Двійник»" in w and "у файлі" in w
                   for w in report["warnings"])

    async def test_a_clash_that_was_there_is_only_listed(self, admin_client, branch):  # noqa: F811
        source = await _export(admin_client, branch["id"])
        [point] = await _add(Enterprise(branch_id=branch["id"], enterprise_name="Друге місце"))
        [link] = await _add(EnterpriseDevice(
            enterprise_id=point, device_id=branch["device2003"],
            installed_from=datetime(2025, 1, 1)))
        report = await _done(admin_client, source)
        assert any("Друге місце" in w and "до цієї зміни" in w for w in report["warnings"])

        # An import that ends it can be undone, clash and all.
        end = await _export(admin_client, branch["id"])
        _section(end, "enterprises", "ТОВ Млин")["devices"][0]["removed_at"] = (
            "2025-01-01T00:00:00")
        report = await _done(admin_client, end)
        assert not any("двома точками" in w for w in report["warnings"])
        undone = await _undo(admin_client, branch["id"], report["snapshot_id"])
        assert undone["applied"] and await _get(EnterpriseDevice, link)
        assert any("двома точками" in w for w in undone["warnings"])


async def test_a_line_that_may_be_another_one(admin_client, branch):  # noqa: F811
    file = _v1(await _export(admin_client, branch["id"]))
    one, two = file["lumgs"][0]["calcs"][0]["lines"]
    one["name"] = "Лише назва"
    assert (await _done(admin_client, file))["conflicts"] == []
    two.update(name="Зовсім інша", meter=True)
    report = await _done(admin_client, file)
    [notice] = report["conflicts"]
    assert (notice["entity"], notice["reason"], notice["blocking"]) == (
        "gas_volume_line", "line_differs", False)
    assert "Лінія 2" in notice["message"] and "Зовсім інша" in notice["message"]


async def test_the_report_says_what_dpd_will_be_asked(admin_client, branch):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    # Three correctors at two active points; №2003 has an archive already.
    await _add(DpdHourlyArchive(device_id=branch["device2003"], stamp=datetime(2026, 1, 1)),
               DpdDailyArchive(device_id=branch["device2003"], day=date(2026, 1, 1)))
    report = await _done(admin_client, source)
    [points] = [w for w in report["warnings"] if "активних точок" in w]
    assert "точок: 3." in points and "архіву: 2" in points and "01.01.2024" in points
    [lines] = [w for w in report["warnings"] if "лініях ДПД" in w]
    assert "ДПД: 2." in lines and "найраніша 01.01.2024" in lines
    assert report["dpd_requests"] == {
        "correctors": 3, "without_archive": 2, "since": "2024-01-01",
        "lines": 2, "lines_without_archive": 2, "lines_since": "2024-01-01"}

    _section(source, "enterprises", "ТОВ Завод")["active"] = False
    for line in source["dpd_lines"]:
        line["active"] = False
    report = await _done(admin_client, source)
    assert report["dpd_requests"] == {
        "correctors": 1, "without_archive": 0, "since": None,
        "lines": 0, "lines_without_archive": 0, "lines_since": None}
    said = " ".join(report["warnings"])
    assert "точок: 1." in said and "архіву: 0" in said and "лініях ДПД" not in said

    source["enterprises"], source["poll_devices"] = [], []
    for point in (branch["mill"], branch["factory"]):
        await _set(Enterprise, point, active=False)
    assert (await _import(admin_client, source, apply=False))["dpd_requests"] is None


# ─── Broken files ─────────────────────────────────────────────────────────────

BAD = [None, 5, -(10 ** 30), 10 ** 30, 1.5, "x", "", "\x00", "\ud800", "x" * 5000, True, [], [1],
       {}, {"a": 1}, "2024-01-01T00:00:00+02:00"]


def _broken(source):
    """The document with every value of it in turn replaced or left out; of a
    list, in its first entry."""
    def paths(value, path=()):
        if path:
            yield path
        entries = value.items() if isinstance(value, dict) else (
            [(0, value[0])] if isinstance(value, list) and value else [])
        for key, entry in entries:
            yield from paths(entry, (*path, key))

    for path in paths(source):
        for bad in (*BAD, ...):
            out = copy.deepcopy(source)
            owner = out
            for key in path[:-1]:
                owner = owner[key]
            if bad is ...:
                del owner[path[-1]]
            else:
                owner[path[-1]] = bad
            yield path, bad, out


async def test_broken_files_are_answered(admin_client, branch):  # noqa: F811
    """No generated file may crash: the reader refuses it with a reason, and
    whatever the reader lets through the import can handle."""
    from backend.services.config_transfer import bundle as bundles
    from backend.services.config_transfer.report import BundleError

    source = await _export(admin_client, branch["id"])
    source["notes"] = {"будь-що": [1]}
    before = await _dump()
    refused = passed = 0
    for path, bad, file in _broken(source):
        try:
            bundles.read(file, [])
        except BundleError as exc:
            assert len(str(exc)) > 10, (path, bad)
            refused += 1
            continue
        passed += 1
        resp = await admin_client.post("/grmu_branch/config-import", files=_file(file))
        assert resp.status_code == 200, (path, bad, resp.text)
    assert refused > 1500 and passed > 100
    assert await _dump() == before


@pytest.mark.parametrize("spoil, where", [
    (lambda b: b["lumgs"][0]["calcs"][0].update(address="дванадцять"), "lumgs[0].calcs[0].address"),
    (lambda b: b.update(enterprises="немає"), "enterprises"),
    (lambda b: b.update(catalog=[5]), "catalog[0]"),
    (lambda b: b["branch"].update(data_path="x"), "branch.data_path"),
    (lambda b: b["branch"]["dpd_credential"].update(timeout_sec="x"), "timeout_sec"),
    (lambda b: b["poll_devices"][0].pop("target"), "poll_devices[0].target"),
    (lambda b: b["poll_devices"][0].update(repeat_count=None), "poll_devices[0].repeat_count"),
    (lambda b: b["device_mappings"][0].update(ser_num=10 ** 12), "device_mappings[0].ser_num"),
    (lambda b: b["enterprises"][0].update(uid="не-uuid"), "enterprises[0].uid"),
    (lambda b: b["poll_devices"][0].update(device_password=["таємниця"]), "device_password"),
    (lambda b: b.update(enterprises=b["enterprises"][:1] * 8001), "забагато"),
])
async def test_a_broken_file_is_400_with_the_place(admin_client, branch, spoil, where):  # noqa: F811
    file = await _export(admin_client, branch["id"])
    spoil(file)
    resp = await _apply(admin_client, file)
    assert resp.status_code == 400 and where in resp.json()["detail"]
    assert "таємниця" not in resp.text


@pytest.mark.parametrize("content", [
    b"[" * 200000, b'{"a":' * 5000 + b"1" + b"}" * 5000, b"\xff\xfe", b"", b"{",
    b'{"format": NaN}', b'{"format": 1e999}', b'{"format": ' + b"1" * 6000 + b"}"],
    ids=["deep list", "deep object", "bytes", "empty", "cut", "nan", "infinity", "long number"])
async def test_not_json(admin_client, content):
    resp = await admin_client.post("/grmu_branch/config-import", files={
        "file": ("b.json", content, "application/json")})
    assert resp.status_code == 400, resp.text


@pytest.fixture
def lenient_json(mocker):
    """json.loads as on an interpreter that never gives up on depth (3.12 on
    Linux parses 5000 levels): it always parses, so only the explicit limit
    can refuse. `answer` is what it parses every text into."""
    from types import SimpleNamespace

    from backend.api.endpoints import grmu_branch_ep

    said = {"answer": {}}
    # The endpoint module's own reference only: login reads JSON too.
    mocker.patch.object(grmu_branch_ep, "json", SimpleNamespace(
        loads=lambda raw, **_: said["answer"], dumps=json.dumps))
    return said


def _deep(kind: str, levels: int) -> str:
    opening, closing = ("[", "]") if kind == "list" else ('{"a":', "}")
    return opening * levels + "1" + closing * levels


@pytest.mark.parametrize("kind", ["list", "object"])
def test_nesting_up_to_the_limit(lenient_json, kind):
    from backend.api.endpoints.grmu_branch_ep import MAX_JSON_DEPTH, _strict_json

    assert MAX_JSON_DEPTH == 64
    _strict_json(_deep(kind, 64))
    with pytest.raises(ValueError, match="надто глибока вкладеність"):
        _strict_json(_deep(kind, 65))


@pytest.mark.parametrize("text", [
    '["' + "[" * 100 + '"]',                      # brackets inside a string
    '{"a": "' + "{" * 100 + '"}',
    r'["\"' + "[" * 100 + '"]',                  # an escaped quote does not end it
    r'["\\\"' + "{[" * 100 + '"]',               # nor one after an escaped backslash
])
def test_strings_are_not_counted(lenient_json, text):
    from backend.api.endpoints.grmu_branch_ep import _strict_json

    _strict_json(text)


def test_an_escaped_backslash_ends_the_string(lenient_json):
    r"""'\\' is a backslash, so the quote after it closes the string."""
    from backend.api.endpoints.grmu_branch_ep import _strict_json

    with pytest.raises(ValueError, match="надто глибока"):
        _strict_json(r'["\\", ' + _deep("list", 64) + "]")


@pytest.mark.parametrize("text", [
    '["' + r"\"" * 200_000,                       # unterminated, every quote escaped
    '["' + r"\\\"" * 100_000 + "[" * 100,
    '"' * 200_001,                                # a run of empty strings, the last open
], ids=["escaped quotes", "escaped backslash and quote", "empty strings"])
def test_an_unterminated_string_takes_no_time(text):
    """It used to take time quadratic in its length: 3.7 s at 32 KB, about an
    hour at a megabyte, with the worker's event loop standing still."""
    from backend.api.endpoints.grmu_branch_ep import _check_nesting

    started = time.perf_counter()
    _check_nesting(text)
    assert time.perf_counter() - started < 1


async def test_an_unterminated_string_is_a_quick_400(admin_client):
    started = time.perf_counter()
    resp = await admin_client.post("/grmu_branch/config-import", files={
        "file": ("b.json", ('["' + r"\"" * 200_000).encode(), "application/json")})
    assert resp.status_code == 400 and "не читається як JSON" in resp.json()["detail"]
    assert time.perf_counter() - started < 3


async def test_the_file_is_parsed_off_the_event_loop(admin_client, mocker):
    from backend.api.endpoints import grmu_branch_ep

    real = asyncio.to_thread
    calls = []

    async def to_thread(func, *args, **kwargs):
        calls.append(func)
        return await real(func, *args, **kwargs)

    mocker.patch.object(grmu_branch_ep.asyncio, "to_thread", to_thread)
    for content in (b"[" * 100, b"\xff\xfe"):           # too deep, and not UTF-8
        resp = await admin_client.post("/grmu_branch/config-import", files={
            "file": ("b.json", content, "application/json")})
        assert resp.status_code == 400 and "не читається як JSON" in resp.json()["detail"]
    # asyncio is one module for everybody: count only the endpoint's own calls.
    assert len([f for f in calls if "import_branch_config" in f.__qualname__]) == 2


@pytest.mark.parametrize("kind", ["list", "object"])
async def test_a_deep_file_is_a_400_on_any_python(admin_client, branch, lenient_json, kind):  # noqa: F811
    lenient_json["answer"] = await _export(admin_client, branch["id"])
    resp = await admin_client.post("/grmu_branch/config-import", files={
        "file": ("b.json", _deep(kind, 5000).encode(), "application/json")})
    assert resp.status_code == 400 and "надто глибока" in resp.json()["detail"]


@pytest.mark.parametrize("field", ["decisions", "lumg_map"])
async def test_deep_form_fields_are_a_400(admin_client, branch, lenient_json, field):  # noqa: F811
    file = json.dumps(await _export(admin_client, branch["id"])).encode()
    lenient_json["answer"] = json.loads(file)
    resp = await admin_client.post(
        "/grmu_branch/config-import", data={field: _deep("object", 65)},
        files={"file": ("b.json", file, "application/json")})
    assert resp.status_code == 400 and "надто глибока" in resp.json()["detail"]


async def test_deep_and_unprintable_notes(admin_client, branch):  # noqa: F811
    """Not read, but repeated in the report."""
    deep = value = {}
    for _ in range(200):
        value["a"] = value = {}
    for notes in (deep, {"a": "\ud800"}):
        file = {**await _export(admin_client, branch["id"]), "notes": notes}
        assert (await _apply(admin_client, file)).status_code == 400


# ─── A lost connection ────────────────────────────────────────────────────────


def _lost() -> OperationalError:
    return OperationalError("COMMIT", None, ConnectionError("connection was closed"))


async def test_lost_in_commit(admin_client, branch, mocker):  # noqa: F811
    source = await _export(admin_client, branch["id"])
    source["lumgs"][0]["calcs"][0]["lines"][0]["name"] = "Нова назва"
    real = AsyncSession.commit

    async def commit(self):
        await real(self)
        raise _lost()

    patched = mocker.patch.object(AsyncSession, "commit", commit)
    resp = await _apply(admin_client, source)
    mocker.stop(patched)
    assert resp.status_code == 503 and resp.json()["code"] == "result_unknown"
    assert "невідомий" in resp.json()["detail"] and "збережених станів" in resp.json()["detail"]
    # It had been saved, as the list of states shows.
    assert await _all(Line, Line.name == "Нова назва") and await _all(BranchConfigSnapshot)


async def test_lost_before_commit(admin_client, branch, mocker):  # noqa: F811
    async def gone(*_args):
        raise _lost()

    mocker.patch("backend.services.config_transfer.writing.Writer._cards", gone)
    resp = await _apply(admin_client, await _export(admin_client, branch["id"]))
    assert resp.status_code == 503 and "нічого не змінено" in resp.json()["detail"]
    assert resp.json()["code"] == "connection_lost"


async def test_a_loader_that_holds_on(admin_client, branch, mocker):  # noqa: F811
    """The wait for its rows is limited, and the answer says to try later."""
    mocker.patch("backend.services.config_transfer.writing.LOCK_WAIT_SECONDS", 0.3)
    source = await _export(admin_client, branch["id"])
    source["poll_devices"] = []
    _section(source, "enterprises", "ТОВ Млин")["devices"][0]["ser_num"] = 7777
    async with async_session_factory() as loader:
        loader.add(DpdHourlyArchive(
            device_id=branch["device2003"], stamp=datetime(2026, 1, 1)))
        await loader.flush()
        async with asyncio.timeout(20):
            resp = await _apply(admin_client, source)
        await loader.rollback()
    assert resp.status_code == 409 and "зайнято" in resp.json()["detail"]
    assert resp.json()["code"] == "db_busy"


async def test_the_waits_are_limited_together(admin_client, branch, mocker):  # noqa: F811
    """Several loaders, each of them letting go before one wait would end."""
    mocker.patch("backend.services.config_transfer.writing.LOCK_WAIT_SECONDS", 1)
    source = await _export(admin_client, branch["id"])
    for lumg in source["lumgs"]:
        for calc in lumg["calcs"]:
            for line in calc["lines"]:
                line["line"] += 10
    lines = [x.id for x in await _all(Line)]
    before = await _dump()

    async def loader(line_id, seconds):
        async with async_session_factory() as session:
            session.add(HourlyArchive(
                period=datetime(2026, 1, 1), volume=1.0, w_volume_dp=0.0, pressure=5.0,
                temperature=20.0, density=0.7, line_id=line_id))
            await session.flush()
            await asyncio.sleep(seconds)
            await session.rollback()

    loaders = [asyncio.create_task(loader(x, 0.7 * (i + 1))) for i, x in enumerate(lines)]
    await asyncio.sleep(0.2)
    started = time.monotonic()
    resp = await _apply(admin_client, source)
    waited = time.monotonic() - started
    await asyncio.gather(*loaders)
    assert resp.status_code == 409 and resp.json()["code"] == "db_busy"
    assert waited < 1.9
    assert await _dump() == before
    assert (await _apply(admin_client, source)).json()["applied"]


async def test_the_whole_request_is_limited(admin_client, branch, mocker):  # noqa: F811
    """Whatever it is that takes long: here a row that a screen holds."""
    mocker.patch("backend.api.endpoints.grmu_branch_ep._TRANSFER_LIMIT_SECONDS", 1)
    source = await _export(admin_client, branch["id"])
    source["lumgs"][0]["calcs"][0]["lines"][0]["name"] = "Нова назва"
    before = await _dump()
    async with async_session_factory() as screen:
        await screen.execute(
            text("SELECT id FROM enterprise WHERE id = :id FOR UPDATE"), {"id": branch["mill"]})
        for point in source["enterprises"]:
            point["active"] = False
        started = time.monotonic()
        resp = await _apply(admin_client, source)
        assert time.monotonic() - started < 3       # one wait for a row alone is 5 s
        # Nothing of ours is left behind, no open transaction either.
        assert (await screen.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND state = 'idle in transaction' AND pid <> pg_backend_pid()"))).scalar() == 0
        await screen.rollback()
    assert resp.status_code == 409 and resp.json()["code"] == "db_busy"
    assert "надто довго" in resp.json()["detail"] and "архів" not in resp.json()["detail"]
    assert await _dump() == before


async def test_a_deadlock_is_no_fault(admin_client, branch, mocker):  # noqa: F811
    """Whichever row it is about, the answer is to try again."""
    from sqlalchemy.exc import DBAPIError

    class Deadlock(Exception):
        sqlstate = "40P01"

    async def dead(*_args):
        raise DBAPIError("UPDATE", None, Deadlock())

    mocker.patch("backend.services.config_transfer.writing.Writer._cards", dead)
    source = await _export(admin_client, branch["id"])
    source["lumgs"][0]["calcs"][0]["lines"][0]["name"] = "Нова назва"
    before = await _dump()
    resp = await _apply(admin_client, source)
    assert resp.status_code == 409 and resp.json()["code"] == "db_busy"
    assert "завантаженням" in resp.json()["detail"] and await _dump() == before


async def test_another_import_at_work(admin_client, branch):  # noqa: F811
    from backend.services.branch_config_transfer import _IMPORT_LOCK

    async with async_session_factory() as other:
        await other.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _IMPORT_LOCK})
        resp = await _apply(admin_client, await _export(admin_client, branch["id"]))
        await other.rollback()
    assert resp.status_code == 409 and resp.json()["code"] == "import_running"
    assert "Інший імпорт" in resp.json()["detail"]


# ─── The wrong branch, chosen by hand ─────────────────────────────────────────


async def test_a_choice_by_hand_is_checked(admin_client, branch):  # noqa: F811
    source = _own_correctors(await _export(admin_client, branch["id"]))
    source["branch"].update(uid=str(uuid.uuid4()), name="Нова філія")
    [other] = await _add(GrmuBranch(name="Зовсім інша"))
    # Empty: exactly what a first transfer is made into.
    assert (await _import(
        admin_client, source, apply=False, target_branch_id=other))["conflicts"] != []
    assert all(not c["blocking"] for c in (await _import(
        admin_client, source, apply=False, target_branch_id=other))["conflicts"])

    [lumg] = await _add(Lumg(name="Інший ЛУМГ", branch_id=other))
    [calc] = await _add(GasVolumeCalc(lumg_id=lumg, address=1, name="ГРС", c_time=7))
    await _add(Line(gas_volume_calc_id=calc, line=1, name="Чужа", meter=False))
    [conflict] = _blocking(await _import(admin_client, source, target_branch_id=other))
    assert (conflict["reason"], conflict["candidates"][0]["id"]) == ("branch_mismatch", other)
    assert (await _get(GrmuBranch, other)).name == "Зовсім інша"

    key = conflict["key"]
    report = await _import(admin_client, source, apply=False, target_branch_id=other,
                           decisions={key: {"create": True}})
    assert report["matched_by"] == "new" and report["created"]["grmu_branch"] == 1
    report = await _done(admin_client, source, target_branch_id=other,
                         decisions={key: {"use": other}})
    assert report["branch_id"] == other


# ─── An outdated preview ──────────────────────────────────────────────────────


class TestFingerprint:
    async def test_the_preview_can_be_applied(self, admin_client, branch):  # noqa: F811
        file = _other_server(await _export(admin_client, branch["id"]))
        preview = await _import(admin_client, file, apply=False, mode="restore")
        assert len(preview["fingerprint"]) == 64
        resp = await admin_client.post(
            "/grmu_branch/config-import", params={"dry_run": False, "mode": "restore"},
            files=_file(file), data={"fingerprint": preview["fingerprint"]})
        assert resp.json()["applied"] and resp.json()["fingerprint"] == preview["fingerprint"]

        url = (f"/grmu_branch/{branch['id']}/config-snapshots/"
               f"{resp.json()['snapshot_id']}/apply")
        preview = (await admin_client.post(url)).json()
        # An archive that grows meanwhile is no reason to look again.
        await _add(DpdHourlyArchive(
            device_id=branch["device2003"], stamp=datetime(2026, 1, 1)))
        resp = await admin_client.post(
            url, params={"dry_run": False}, json={"fingerprint": preview["fingerprint"]})
        assert resp.status_code == 200 and resp.json()["applied"]

    async def test_a_new_branch(self, admin_client, branch):  # noqa: F811
        file = _own_correctors(await _export(admin_client, branch["id"]))
        file["branch"].update(uid=str(uuid.uuid4()), name="Друга")
        seen = (await _import(admin_client, file, apply=False))["fingerprint"]
        assert (await _apply(admin_client, file, fingerprint=seen)).json()["applied"]

    @pytest.mark.parametrize("what", [
        "state", "new row", "unmentioned state", "file", "choice", "gone bad"])
    async def test_a_change_after_the_preview(self, admin_client, branch, what):  # noqa: F811
        file = await _export(admin_client, branch["id"])
        file["enterprises"][0]["active"] = False
        [extra] = await _add(DpdLine(branch_id=branch["id"], name="Лише тут"))
        seen = (await _import(admin_client, file, apply=False))["fingerprint"]
        params = {"dry_run": False}
        if what == "state":
            await _set(Enterprise, branch["mill"], enterprise_name="Змінено після перегляду")
        elif what == "unmentioned state":
            await _set(DpdLine, extra, description="у звіті цього не видно")
        elif what == "new row":
            await _add(DpdLine(branch_id=branch["id"], name="Нова тут"))
        elif what == "file":
            file["enterprises"][1]["active"] = False
        elif what == "choice":
            params["mode"] = "restore"
        else:
            await _set(GasVolumeCalc, branch["calc2"], address=41)
            await _add(GasVolumeCalc(
                lumg_id=branch["lumg2"], address=40, name="Інший", c_time=7))
        before = await _dump()
        resp = await admin_client.post(
            "/grmu_branch/config-import", params=params, files=_file(file),
            data={"fingerprint": seen})
        assert resp.status_code == 409 and "Після перегляду" in resp.json()["detail"]
        assert "цей запит нічого не змінив" in resp.json()["detail"]
        assert "збережені стани" in resp.json()["detail"]
        assert resp.json()["code"] == "preview_outdated"
        assert await _dump() == before

    async def test_an_undo_after_a_change(self, admin_client, branch):  # noqa: F811
        report = await _done(admin_client, await _export(admin_client, branch["id"]))
        url = f"/grmu_branch/{branch['id']}/config-snapshots/{report['snapshot_id']}/apply"
        seen = (await admin_client.post(url)).json()["fingerprint"]
        await _set(Enterprise, branch["mill"], enterprise_name="Змінено після перегляду")
        for body, code in (({"fingerprint": seen}, 409), ({}, 200)):
            resp = await admin_client.post(url, params={"dry_run": False}, json=body)
            assert resp.status_code == code

    async def test_nothing_to_apply_has_none(self, admin_client, branch):  # noqa: F811
        file = await _export(admin_client, branch["id"])
        await _set(GasVolumeCalc, branch["calc2"], address=41)
        await _add(GasVolumeCalc(lumg_id=branch["lumg2"], address=40, name="Інший", c_time=7))
        report = await _import(admin_client, file, apply=False)
        assert report["fingerprint"] is None and _blocking(report)
