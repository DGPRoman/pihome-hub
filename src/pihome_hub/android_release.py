"""Keeping the hub's copy of the Android app at the latest release.

``pihome-hub-admin app update`` runs this, by hand or from the daily timer that
``deploy/install.sh`` sets up. The fetching, checking and installing are
:mod:`pihome_hub.releases`; what is particular to the app is here: its one asset
is the ``.apk``, and an older ``versionCode`` is never put over a newer one.

A release that passes its checksum may still not be the app's own: whether it was
signed by the app's key is Android's to decide, and a phone refuses an update
signed by any other.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2

from pihome_hub import releases
from pihome_hub.android import AndroidApp, AppFile, NotAnApkError, install_apk
from pihome_hub.releases import Outcome, Release, ReleaseError, UpdateResult

__all__ = [
    "APP",
    "REPOSITORY",
    "Outcome",
    "Release",
    "ReleaseError",
    "UpdateResult",
    "latest_release",
    "update",
]

#: The repository the app is released from.
REPOSITORY: Final = "DGPRoman/pihome-android"

#: Looked up when an update runs, so a test can hand it a fake GitHub.
_client = releases.client


def _refuse_a_downgrade(download: Path, installed: AppFile | None, release: Release) -> None:
    """A phone cannot install an older version over a newer one, so do not offer it."""
    if installed is None or installed.version_code is None:
        return
    candidate = AndroidApp(download).describe()
    if candidate is None or candidate.version_code is None:
        msg = f"{release.asset_name} has no readable version"
        raise NotAnApkError(msg)
    if candidate.version_code < installed.version_code:
        msg = (
            f"{release.tag} is older than the {installed.version_name} already offered; "
            "nothing was installed"
        )
        raise ReleaseError(msg)


APP: Final = releases.Channel[AppFile](
    what="APK",
    asset="*.apk",
    describe=lambda path: AndroidApp(path).describe(),
    install=install_apk,
    version=lambda app: app.version_name,
    refuse_a_downgrade=_refuse_a_downgrade,
)


def latest_release(client: httpx2.Client, repository: str = REPOSITORY) -> Release:
    return releases.latest_release(client, repository, APP)


def update(
    target: Path,
    *,
    repository: str = REPOSITORY,
    client_factory: Callable[[], httpx2.Client] | None = None,
) -> UpdateResult[AppFile]:
    """Install the latest release at ``target`` unless it is already the one there."""
    return releases.update(
        APP, target, repository=repository, client_factory=client_factory or _client
    )
