"""The Android app the server hands out.

Kept like the poll agent's build (agent_installer.py): an artifact put into a
folder, hlviewer-<version>.apk. The newest is told by its version, numerically,
since the phone compares versions too.

A file still being copied, or one that goes away while it is read, is no file:
the next lower version is handed out, or none.
"""
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterator, Optional

_PART = r"(0|[1-9][0-9]{0,5})"
NAME_RE = re.compile(rf"hlviewer-{_PART}\.{_PART}\.{_PART}\.apk")


@dataclass(frozen=True)
class AppPackage:
    version: str
    size: int
    sha256: str
    file_name: str


def _candidates(directory: str | Path) -> Iterator[tuple[str, Path]]:
    """(version, path), the highest version first."""
    try:
        names = [p.name for p in Path(directory).iterdir()]
    except OSError:
        return
    found = [(tuple(map(int, m.groups())), name)
             for name in names if (m := NAME_RE.fullmatch(name))]
    for version, name in sorted(found, reverse=True):
        yield ".".join(map(str, version)), Path(directory) / name


def _read(path: Path) -> bytes:
    """The whole file, a few megabytes: what is sent is then one state of it,
    whatever happens to the file meanwhile."""
    data = path.read_bytes()
    # The directory of a zip is at its very end, so a part of one has none.
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise OSError(f"{path.name} is not a whole APK")
    return data


@lru_cache(maxsize=8)
def _sha256(path: Path, size: int, mtime_ns: int) -> str:
    """Per process, and only to spare the reading: each worker comes to the same
    by itself. A failure is not remembered."""
    data = _read(path)
    if len(data) != size:
        raise OSError(f"{path.name} is being written")
    return hashlib.sha256(data).hexdigest()


def find_app(directory: str | Path) -> Optional[AppPackage]:
    for version, path in _candidates(directory):
        try:
            stat = path.stat()
            sha256 = _sha256(path, stat.st_size, stat.st_mtime_ns)
        except OSError:
            continue
        return AppPackage(version, stat.st_size, sha256, path.name)
    return None


def read_app(directory: str | Path) -> Optional[tuple[str, bytes]]:
    """File name and content of what find_app describes."""
    for _, path in _candidates(directory):
        try:
            return path.name, _read(path)
        except OSError:
            continue
    return None
