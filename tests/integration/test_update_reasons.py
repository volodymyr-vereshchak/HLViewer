"""«Оновлення даних»: what cannot run is refused at once, and what failed says
why. Real archives in a temporary folder, read by the real engines."""

import os
import struct
import zipfile

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from backend.db.engine import async_session_factory
from backend.db.models import UpdateJob
from backend.db.models.lumg_model import Lumg, LumgDataPath, LumgEisCode
from backend.hl_engine import main as engine_main, update_job_lock

KNOWN, OTHER, STRANGER = "56ZOPDNP40031011", "56ZOPDNP4006102L", "56ZXXXXX99999999"
SCREEN = "Адміністрування → Мережа → «Шляхи до даних»"


def _days() -> bytes:
    return b"".join(
        struct.pack("=3B6f", 12, day, 24, 24000.0 + day, 0.0, 2.4, 5.2, 20.5, 0.7)
        for day in range(1, 4))


def _zip(folder, name, members: dict) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with zipfile.ZipFile(path, "w") as z:
        for inner, data in members.items():
            z.writestr(inner, data)
    return path


def _slashes(path) -> str:
    """As the screen stores a path: forward slashes stay an absolute path."""
    return str(path).replace("\\", "/")


@pytest_asyncio.fixture
async def place(seed_topology, tmp_path, monkeypatch):
    """The topology's ЛУМГ, a second one, the job row, and a folder to read.
    The temp folders go under tmp_path, as they would under /app."""
    monkeypatch.chdir(tmp_path)
    async with async_session_factory() as session:
        session.add(UpdateJob(id=1, status="idle"))
        second = Lumg(name="Другий ЛУМГ", branch_id=seed_topology["branch"])
        session.add(second)
        await session.commit()
        ids = {**seed_topology, "second": second.id, "inbox": tmp_path / "inbox"}
    return ids


async def _path(lumg_id, path, active=True):
    async with async_session_factory() as session:
        session.add(LumgDataPath(lumg_id=lumg_id, path=_slashes(path), active=active))
        await session.commit()


async def _codes(**codes):
    async with async_session_factory() as session:
        for code, lumg_id in codes.items():
            session.add(LumgEisCode(lumg_id=lumg_id, eis_code=code))
        await session.commit()


async def _run(client, lumg_id=None) -> dict:
    resp = await client.post("/update_data/" + (f"{lumg_id}" if lumg_id else ""))
    assert resp.status_code == 202, resp.text
    state = (await client.get("/update_data/status")).json()
    assert state["status"] != "running"
    return state


# ─── a. Nothing to read: refused at once ──────────────────────────────────────


async def test_no_path_at_all_is_a_409(admin_client, place):
    resp = await admin_client.post("/update_data/")
    assert resp.status_code == 409
    assert "Немає жодного увімкненого шляху" in resp.json()["detail"]
    assert SCREEN in resp.json()["detail"]
    assert await update_job_lock.acquire() is not None      # the lock was not taken


async def test_switched_off_paths_are_named(admin_client, place):
    await _path(place["lumg"], place["inbox"], active=False)
    detail = (await admin_client.post("/update_data/")).json()["detail"]
    assert "Вимкнено шляхи ЛУМГ: «TESTLUMG»" in detail and SCREEN in detail


@pytest.mark.parametrize("state, said", [
    (None, "Для ЛУМГ «TESTLUMG» не задано шлях до архівів"),
    (False, "Шлях до архівів ЛУМГ «TESTLUMG» вимкнено")])
async def test_one_lumg_without_a_path(admin_client, place, state, said):
    if state is not None:
        await _path(place["lumg"], place["inbox"], active=state)
    resp = await admin_client.post(f"/update_data/{place['lumg']}")
    assert resp.status_code == 409 and said in resp.json()["detail"]
    assert SCREEN in resp.json()["detail"]
    assert (await admin_client.get("/update_data/status")).json()["status"] == "idle"


async def test_an_unknown_lumg_is_a_404(admin_client, place):
    resp = await admin_client.post("/update_data/999999")
    assert resp.status_code == 404 and "999999" in resp.json()["detail"]


# ─── b, c. What failed, and why ───────────────────────────────────────────────


async def test_everything_read_says_nothing(admin_client, place):
    _zip(place["inbox"], "a.zip", {"Src/S012R1D.C24": _days()})
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    assert state["status"] == "done" and state["error"] is None
    assert state["lumgs"] == {str(place["lumg"]): "done"} and state["lumg_errors"] == {}


async def test_a_missing_folder(admin_client, place):
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    lumg = str(place["lumg"])
    assert state["status"] == "error" and state["lumgs"] == {lumg: "error"}
    said = state["lumg_errors"][lumg]
    assert "не знайдено або вона недоступна із сервера" in said
    assert _slashes(place["inbox"]) in said
    assert state["error"].startswith("Не оновлено ЛУМГ: 1 з 1.") and said in state["error"]


async def test_a_folder_without_archives(admin_client, place):
    place["inbox"].mkdir()
    (place["inbox"] / "readme.txt").write_text("x")
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    assert state["status"] == "error"
    assert "немає архівів (*.zip)" in state["lumg_errors"][str(place["lumg"])]


async def test_archives_without_data(admin_client, place):
    """It used to say "done" having read nothing."""
    _zip(place["inbox"], "a.zip", {"Src/readme.txt": b"nothing"})
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    assert state["status"] == "error"
    assert "немає даних" in state["lumg_errors"][str(place["lumg"])]


async def test_an_unreadable_archive_among_good_ones(admin_client, place):
    _zip(place["inbox"], "good.zip", {"Src/S012R1D.C24": _days()})
    (place["inbox"] / "broken.zip").write_bytes(b"PK\x03\x04 not a zip at all")
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    lumg = str(place["lumg"])
    assert state["status"] == "partial" and state["lumgs"] == {lumg: "done"}
    assert "Не вдалося прочитати архіви (1): broken.zip" in state["lumg_errors"][lumg]
    assert "із зауваженнями" in state["error"]


async def test_only_unreadable_archives(admin_client, place):
    place["inbox"].mkdir()
    (place["inbox"] / "broken.zip").write_bytes(b"not a zip")
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    assert state["status"] == "error"
    said = state["lumg_errors"][str(place["lumg"])]
    assert "broken.zip" in said and "немає даних" in said


async def test_folders_with_unknown_codes(admin_client, place):
    """Two ЛУМГ on one path: one has its folder, the other none; a third
    folder belongs to nobody here."""
    _zip(place["inbox"], "a.zip", {
        f"Src/{KNOWN}/S012R1D.C24": _days(), f"Src/{STRANGER}/S013R1D.C24": _days(),
        "Src/202609/S014R1D.C24": _days()})
    await _path(place["lumg"], place["inbox"])
    await _path(place["second"], place["inbox"])
    await _codes(**{KNOWN: place["lumg"], OTHER: place["second"]})
    state = await _run(admin_client)
    mine, other = str(place["lumg"]), str(place["second"])
    assert state["status"] == "partial"
    assert state["lumgs"] == {mine: "done", other: "error"}
    assert STRANGER in state["lumg_errors"][mine] and "202609" not in state["lumg_errors"][mine]
    assert "немає папок з кодами ЄІС цього ЛУМГ" in state["lumg_errors"][other]
    assert STRANGER in state["lumg_errors"][other]
    assert state["error"] == ("Не оновлено ЛУМГ: 1 з 2. " + state["lumg_errors"][other])


async def test_codes_nobody_here_has(admin_client, place):
    """No code is known: everything is read into the ЛУМГ, as before, and said."""
    _zip(place["inbox"], "a.zip", {f"Src/{STRANGER}/S012R1D.C24": _days()})
    await _path(place["lumg"], place["inbox"])
    state = await _run(admin_client)
    assert state["status"] == "partial" and state["lumgs"] == {str(place["lumg"]): "done"}
    assert "без поділу за кодами" in state["lumg_errors"][str(place["lumg"])]


async def test_a_processing_error_is_short(admin_client, place, mocker):
    _zip(place["inbox"], "a.zip", {"Src/S012R1D.C24": _days()})
    await _path(place["lumg"], place["inbox"])

    async def fails(*_args):
        raise IntegrityError("INSERT INTO daily_archive VALUES (secret)", {"p": "x"}, Exception())

    mocker.patch.object(engine_main, "_run_all_engines_parallel", fails)
    state = await _run(admin_client)
    said = state["lumg_errors"][str(place["lumg"])]
    assert state["status"] == "error"
    assert "помилка бази даних (IntegrityError)" in said and "журналі сервера" in said
    assert "INSERT" not in said and "secret" not in said and "Traceback" not in said


async def test_one_failing_folder_does_not_stop_the_rest(admin_client, place, mocker):
    _zip(place["inbox"], "a.zip", {f"Src/{KNOWN}/S012R1D.C24": _days(),
                                   f"Src/{OTHER}/S013R1D.C24": _days()})
    await _path(place["lumg"], place["inbox"])
    await _codes(**{KNOWN: place["lumg"], OTHER: place["second"]})
    real = engine_main._run_all_engines_parallel

    async def first_fails(path, lumg_id, chunk):
        if path.endswith(KNOWN):
            raise OSError(5, "Input/output error")
        return await real(path, lumg_id, chunk)

    mocker.patch.object(engine_main, "_run_all_engines_parallel", first_fails)
    state = await _run(admin_client)
    assert state["lumgs"] == {str(place["lumg"]): "error", str(place["second"]): "done"}
    assert f"Папка {KNOWN}: помилка читання файлів (Input/output error)" in (
        state["lumg_errors"][str(place["lumg"])])
    assert state["status"] == "partial"


async def test_a_poller_run_is_not_alarmed_by_another_lumgs_archive(place):
    """Given only what is new, an archive with the other ЛУМГ's folder alone
    is no failure of this one — and the paths it returns are as before."""
    zipped = _zip(place["inbox"], "a.zip", {f"Src/{OTHER}/S013R1D.C24": _days()})
    await _path(place["lumg"], place["inbox"])
    await _path(place["second"], place["inbox"])
    await _codes(**{KNOWN: place["lumg"], OTHER: place["second"]})
    progress: dict = {}
    async with async_session_factory() as session:
        failed = await engine_main.update_hostlibs(
            session, progress=progress, archives_by_path={str(place["inbox"]): [zipped]})
    assert failed == set()
    assert update_job_lock.outcome(progress) == ("done", None)


async def test_a_missing_folder_still_counts_as_failed_for_the_poller(place):
    await _path(place["lumg"], place["inbox"])
    async with async_session_factory() as session:
        failed = await engine_main.update_hostlibs(
            session, progress={}, archives_by_path={str(place["inbox"]): ["x.zip"]})
    assert failed == {str(place["inbox"])}


async def test_status_always_has_the_reasons(admin_client, place):
    state = (await admin_client.get("/update_data/status")).json()
    assert state["lumg_errors"] == {} and state["lumgs"] == {}


async def test_the_final_status_and_its_summary():
    assert update_job_lock.outcome({}) == ("done", None)
    assert update_job_lock.outcome({1: "done", 2: "done"}) == ("done", None)
    assert update_job_lock.outcome({1: "error", "_errors": {"1": "Шлях."}}) == (
        "error", "Не оновлено ЛУМГ: 1 з 1. Шлях.")
    status, error = update_job_lock.outcome(
        {1: "error", 2: "error", 3: "done", "_errors": {"1": "А.", "2": "Б."}})
    assert status == "partial" and error == "Не оновлено ЛУМГ: 2 з 3."


async def test_a_long_error_does_not_leave_the_job_running(place):
    """update_job.error holds 2000 characters; a longer one failed the final
    write, and the job stayed "running" until it went stale."""
    token = await update_job_lock.acquire()

    async def work(session, progress):
        raise RuntimeError("x" * 5000)

    await update_job_lock.run_job(work, token)
    state = await update_job_lock.read()
    assert state["status"] == "error" and len(state["error"]) == 2000


# ─── d. Direct ────────────────────────────────────────────────────────────────


async def test_direct_into_a_missing_folder_is_a_400(admin_client, place):
    resp = await admin_client.post("/update_data/direct", json={
        "lumg_id": place["lumg"], "path": _slashes(place["inbox"])})
    assert resp.status_code == 400
    assert "не знайдено або вона недоступна із сервера" in resp.json()["detail"]
    assert (await admin_client.get("/update_data/status")).json()["status"] == "idle"


async def test_direct_refusals(admin_client, place):
    place["inbox"].mkdir()
    for body, code, said in (
        ({"lumg_id": 999999, "path": "x"}, 404, "999999"),
        ({"lumg_id": place["lumg"], "path": " "}, 400, "Вкажіть шлях"),
        ({"lumg_id": place["lumg"], "path": _slashes(place["inbox"])}, 400, "немає архівів"),
    ):
        resp = await admin_client.post("/update_data/direct", json=body)
        assert resp.status_code == code and said in resp.json()["detail"], resp.text


async def test_direct_reads_and_says_what_it_could_not(admin_client, place):
    _zip(place["inbox"], "good.zip", {"Src/S012R1D.C24": _days()})
    (place["inbox"] / "broken.zip").write_bytes(b"not a zip")
    resp = await admin_client.post("/update_data/direct", json={
        "lumg_id": place["lumg"], "path": _slashes(place["inbox"])})
    assert resp.status_code == 202
    state = (await admin_client.get("/update_data/status")).json()
    assert state["status"] == "partial" and state["lumgs"] == {str(place["lumg"]): "done"}
    assert "broken.zip" in state["lumg_errors"][str(place["lumg"])]
