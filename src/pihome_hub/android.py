"""The Android app, kept on the hub for phones that join by invitation.

Somebody given an invitation scans its code with the phone's camera and lands on
the web client's join page. When the app is not installed yet, the page offers it,
downloaded from this hub: on the home network, with no store, no internet and no
third party in between. The file is the release the operator chose to install with
``pihome-hub-admin app install``, and nothing is offered until there is one.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pihome_hub.apk_manifest import ManifestError, read_version
from pihome_hub.offered_file import OfferedFile, replace_atomically, sha256_of

#: What Android expects an APK to be served as.
APK_MEDIA_TYPE: Final = "application/vnd.android.package-archive"

#: Every APK holds both: the manifest that describes the app, and its code.
_REQUIRED_ENTRIES: Final = ("AndroidManifest.xml", "classes.dex")


class NotAnApkError(Exception):
    """A file that is not an Android package, refused before it replaces one that is."""


@dataclass(frozen=True)
class AppFile:
    """The APK this hub offers, as a phone can check it."""

    sha256: str
    size: int
    #: What the APK's manifest declares, so a phone can tell whether it is newer than
    #: the app it runs. None when the manifest could not be read.
    version_code: int | None = None
    version_name: str | None = None


def check_apk(path: Path) -> None:
    """Refuse anything that is not an APK, so a wrong file is never offered to a phone.

    An APK is a zip holding a manifest and code. That is checked, and nothing more:
    whether it is signed, and by whom, is Android's to judge when it is installed.
    """
    if not path.is_file():
        msg = f"{path} is not a file"
        raise NotAnApkError(msg)
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile as exc:
        msg = f"{path} is not an APK: it is not even a zip archive"
        raise NotAnApkError(msg) from exc
    missing = [entry for entry in _REQUIRED_ENTRIES if entry not in names]
    if missing:
        msg = f"{path} is not an APK: it holds no {', '.join(missing)}"
        raise NotAnApkError(msg)


def install_apk(source: Path, target: Path) -> AppFile:
    """Put ``source`` where the hub serves the app from, replacing what was there.

    Written beside the target and renamed over it, so a phone downloading while this
    runs gets the old file or the new one, never half of one.
    """
    check_apk(source)
    replace_atomically(source, target)
    return _describe(target)


def _describe(path: Path) -> AppFile:
    code, name = _version(path)
    return AppFile(
        sha256=sha256_of(path),
        size=path.stat().st_size,
        version_code=code,
        version_name=name,
    )


def _version(path: Path) -> tuple[int | None, str | None]:
    try:
        with zipfile.ZipFile(path) as archive:
            version = read_version(archive.read("AndroidManifest.xml"))
    except (zipfile.BadZipFile, KeyError, ManifestError):
        return None, None
    return version.code, version.name


class AndroidApp(OfferedFile[AppFile]):
    """The APK at ``path``, if there is one, for the routes that offer it."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, _describe)
