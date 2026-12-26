"""The Android app handed out by the server: /notify/app and its download."""
import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest

from backend.services import app_package
from backend.settings import backend_settings


def apk(text="x", size=5000) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("AndroidManifest.xml", text * size)
    return out.getvalue()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setitem(backend_settings, "APP_DIST_DIR", str(tmp_path))
    app_package._sha256.cache_clear()
    return tmp_path


def put(folder, version, content=None):
    content = apk(version) if content is None else content
    (folder / f"hlviewer-{version}.apk").write_bytes(content)
    return content


async def version(client):
    got = await client.get("/notify/app")
    return got.json()["version"] if got.status_code == 200 else got.status_code


@pytest.mark.parametrize("path", ["/notify/app", "/notify/app/download"])
async def test_only_with_a_session(anon_client, folder, path):
    put(folder, "0.1.4")
    got = await anon_client.get(path)
    assert got.status_code == 401 and b"PK" not in got.content


async def test_a_viewer_gets_it(viewer_client, folder):
    await check_both(viewer_client, folder)


async def test_an_admin_gets_it(admin_client, folder):
    await check_both(admin_client, folder)


async def check_both(client, folder):
    content = put(folder, "0.1.4")
    assert (await client.get("/notify/app")).json() == {
        "version": "0.1.4", "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(), "file_name": "hlviewer-0.1.4.apk"}
    # Asked for compressed as every client does, and sent as it is.
    got = await client.get("/notify/app/download", headers={"Accept-Encoding": "gzip"})
    assert (got.status_code, got.content) == (200, content)
    assert {k: got.headers.get(k) for k in (
        "content-type", "content-disposition", "cache-control", "x-content-type-options",
        "content-length", "content-encoding")} == {
        "content-type": "application/vnd.android.package-archive",
        "content-disposition": 'attachment; filename="hlviewer-0.1.4.apk"',
        "cache-control": "no-store", "x-content-type-options": "nosniff",
        "content-length": str(len(content)), "content-encoding": None}


async def test_the_highest_version_by_number(viewer_client, folder):
    for v in ("0.10.0", "0.9.0", "0.9.12"):
        put(folder, v)
    os.utime(folder / "hlviewer-0.10.0.apk", (1, 1))     # the oldest file
    assert await version(viewer_client) == "0.10.0"
    got = await viewer_client.get("/notify/app/download")
    assert 'filename="hlviewer-0.10.0.apk"' in got.headers["content-disposition"]


@pytest.mark.parametrize("missing", [False, True])
async def test_nothing_there(viewer_client, folder, monkeypatch, missing):
    if missing:
        monkeypatch.setitem(backend_settings, "APP_DIST_DIR", str(folder / "none"))
    for path in ("/notify/app", "/notify/app/download"):
        got = await viewer_client.get(path)
        assert (got.status_code, got.json()["detail"]) == (
            404, "Застосунок для Android не завантажено на сервер")


async def test_stray_names(viewer_client, folder):
    for name in ("hlviewer-9.0.0-debug.apk", "hlviewer-9.0.apk", "hlviewer-9.0.0.apk.tmp",
                 "hlviewer-9.0.0.zip", "xhlviewer-9.0.0.apk", "hlviewer-09.0.0.apk",
                 "hlviewer-9.0.0.0.apk", "hlviewer-٩.0.0.apk", "hlviewer-.apk",
                 f"hlviewer-{'9' * 60}.0.0.apk", "app-debug.apk"):
        (folder / name).write_bytes(apk())
    (folder / "hlviewer-9.0.0.apk").mkdir()
    assert await version(viewer_client) == 404
    put(folder, "0.1.4")
    assert await version(viewer_client) == "0.1.4"


async def test_the_client_has_no_say(viewer_client, folder):
    put(folder, "0.1.4")
    (folder / "secret.txt").write_text("s")
    got = await viewer_client.get("/notify/app/download", params={
        "name": "secret.txt", "version": "9.0.0", "path": "../secret.txt"})
    assert 'filename="hlviewer-0.1.4.apk"' in got.headers["content-disposition"]
    for tail in ("secret.txt", "..%2Fsecret.txt", "hlviewer-0.1.4.apk"):
        assert (await viewer_client.get(f"/notify/app/download/{tail}")).status_code == 404


async def test_a_half_copied_file(viewer_client, folder):
    """The one before is handed out until the copy is whole."""
    old, new = put(folder, "0.1.4"), apk("new")
    for part in (b"", new[:len(new) // 2], new[:-30] + bytes(30)):
        put(folder, "0.1.5", part)
        assert await version(viewer_client) == "0.1.4"
        assert (await viewer_client.get("/notify/app/download")).content == old
    put(folder, "0.1.5", new)
    assert await version(viewer_client) == "0.1.5"
    assert (await viewer_client.get("/notify/app/download")).content == new


async def test_a_file_that_goes_away_while_it_is_read(viewer_client, folder, monkeypatch):
    put(folder, "0.1.4")
    put(folder, "0.1.5")
    real = Path.read_bytes

    def gone(self):
        if self.name == "hlviewer-0.1.5.apk":
            self.unlink(missing_ok=True)
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", gone)
    got = await viewer_client.get("/notify/app/download")
    assert (got.status_code, 'hlviewer-0.1.4.apk' in got.headers["content-disposition"]) == (
        200, True)
    put(folder, "0.1.5")
    assert await version(viewer_client) == "0.1.4"


async def test_the_sum_is_made_once(viewer_client, folder, monkeypatch):
    put(folder, "0.1.4")
    reads = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or real(self))
    first = (await viewer_client.get("/notify/app")).json()
    assert (await viewer_client.get("/notify/app")).json() == first and len(reads) == 1
    content = put(folder, "0.1.4", apk("another build", 700))
    assert (await viewer_client.get("/notify/app")).json()["sha256"] == (
        hashlib.sha256(content).hexdigest())
