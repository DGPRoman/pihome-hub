"""A file the hub keeps for others to download: the Android app, the sensor firmware.

Both are put in place the same way, so that a download running at that moment gets
the old file or the new one and never half of one, and both are described by a
checksum that is worked out once per version of the file rather than per request.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Generic, TypeVar

#: What a file is described as: the APK's version and checksum, or the firmware's.
D = TypeVar("D")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reading:
        for chunk in iter(lambda: reading.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def replace_atomically(source: Path, target: Path) -> None:
    """Copy ``source`` over ``target``, written beside it and renamed into place."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.partial")
    try:
        with source.open("rb") as reading, partial.open("wb") as writing:
            shutil.copyfileobj(reading, writing)
            writing.flush()
            os.fsync(writing.fileno())
        partial.chmod(0o644)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


class OfferedFile(Generic[D]):
    """The file at ``path``, if there is one, for the routes that offer it.

    ``describe`` reads the file; its answer is kept until the file changes. A small
    board takes a noticeable moment to hash a few megabytes, and every phone and
    sensor asking would otherwise pay it again. ``describe`` may return None for a
    file it cannot make sense of, which is then offered as if it were not there.
    """

    def __init__(self, path: Path, describe: Callable[[Path], D | None]) -> None:
        self.path = path
        self._describe = describe
        self._lock = Lock()
        self._known: tuple[tuple[int, int, int], D | None] | None = None

    def describe(self) -> D | None:
        """The file as it is now, or None while the hub has nothing to offer."""
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        if not self.path.is_file():
            return None
        version = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        with self._lock:
            if self._known is None or self._known[0] != version:
                self._known = (version, self._describe(self.path))
            return self._known[1]
