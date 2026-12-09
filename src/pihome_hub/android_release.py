"""Keeping the hub's copy of the Android app at the latest release.

``pihome-hub-admin app update`` runs this, by hand or from the daily timer that
``deploy/install.sh`` sets up. The hub asks GitHub for the app's latest release and,
when it is not the one already offered, downloads the APK, checks it against the
SHA-256 published beside it, and installs it the way ``app install`` does.

The hub reaches out, and nothing reaches in: no port is opened for this and no
key is kept. A release that has been tampered with on the way, or that GitHub
serves wrong, fails the checksum. Whether it was signed by the app's own key is
then Android's to decide, and a phone refuses an update signed by any other.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import httpx2

from pihome_hub.android import AndroidApp, AppFile, NotAnApkError, install_apk

#: The repository the app is released from.
REPOSITORY: Final = "DGPRoman/pihome-android"

_API: Final = "https://api.github.com"
_TIMEOUT: Final = httpx2.Timeout(30.0, connect=10.0)
_HEADERS: Final = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "pihome-hub",
    "X-GitHub-Api-Version": "2022-11-28",
}
_SHA256: Final = re.compile(r"\b([0-9a-fA-F]{64})\b")


class ReleaseError(Exception):
    """The latest release could not be fetched, or is not one to install."""


class Outcome(StrEnum):
    INSTALLED = "installed"
    CURRENT = "current"


@dataclass(frozen=True)
class Release:
    tag: str
    apk_name: str
    apk_url: str
    checksum_url: str

    @property
    def version_name(self) -> str:
        return self.tag.removeprefix("v")


@dataclass(frozen=True)
class UpdateResult:
    outcome: Outcome
    release: Release
    app: AppFile


def latest_release(client: httpx2.Client, repository: str = REPOSITORY) -> Release:
    response = _get(client, f"{_API}/repos/{repository}/releases/latest")
    body: dict[str, Any] = response.json()
    tag = str(body.get("tag_name", ""))
    assets = {
        str(asset.get("name")): str(asset.get("browser_download_url"))
        for asset in body.get("assets", [])
    }
    apks = sorted(name for name in assets if name.endswith(".apk"))
    if not tag or len(apks) != 1:
        msg = f"the latest release of {repository} ({tag or 'untagged'}) has no single APK"
        raise ReleaseError(msg)
    apk = apks[0]
    checksum = f"{apk}.sha256"
    if checksum not in assets:
        msg = f"{tag} publishes no {checksum}, so its APK cannot be checked"
        raise ReleaseError(msg)
    return Release(tag=tag, apk_name=apk, apk_url=assets[apk], checksum_url=assets[checksum])


def update(
    target: Path,
    *,
    repository: str = REPOSITORY,
    client_factory: Callable[[], httpx2.Client] | None = None,
) -> UpdateResult:
    """Install the latest release at ``target`` unless it is already the one there."""
    factory = client_factory or _client
    with factory() as client:
        release = latest_release(client, repository)
        installed = AndroidApp(target).describe()
        if installed is not None and installed.version_name == release.version_name:
            return UpdateResult(Outcome.CURRENT, release, installed)

        expected = _expected_checksum(_get(client, release.checksum_url).text, release)
        target.parent.mkdir(parents=True, exist_ok=True)
        download = target.with_name(f".{target.name}.download")
        try:
            actual = _download(client, release.apk_url, download)
            if actual != expected:
                msg = (
                    f"{release.apk_name} does not match its published SHA-256 "
                    f"(got {actual}, expected {expected}); nothing was installed"
                )
                raise ReleaseError(msg)
            _refuse_a_downgrade(download, installed, release)
            app = install_apk(download, target)
        finally:
            download.unlink(missing_ok=True)
    return UpdateResult(Outcome.INSTALLED, release, app)


def _client() -> httpx2.Client:
    return httpx2.Client(headers=_HEADERS, timeout=_TIMEOUT, follow_redirects=True)


def _get(client: httpx2.Client, url: str) -> httpx2.Response:
    try:
        response = client.get(url)
        response.raise_for_status()
    except httpx2.HTTPError as exc:
        msg = f"could not fetch {url}: {exc}"
        raise ReleaseError(msg) from exc
    return response


def _expected_checksum(text: str, release: Release) -> str:
    found = _SHA256.search(text)
    if found is None:
        msg = f"{release.apk_name}.sha256 holds no SHA-256"
        raise ReleaseError(msg)
    return found.group(1).lower()


def _download(client: httpx2.Client, url: str, to: Path) -> str:
    digest = hashlib.sha256()
    try:
        with client.stream("GET", url) as response, to.open("wb") as writing:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                digest.update(chunk)
                writing.write(chunk)
    except httpx2.HTTPError as exc:
        msg = f"could not download {url}: {exc}"
        raise ReleaseError(msg) from exc
    return digest.hexdigest()


def _refuse_a_downgrade(download: Path, installed: AppFile | None, release: Release) -> None:
    """A phone cannot install an older version over a newer one, so do not offer it."""
    if installed is None or installed.version_code is None:
        return
    candidate = AndroidApp(download).describe()
    if candidate is None or candidate.version_code is None:
        msg = f"{release.apk_name} has no readable version"
        raise NotAnApkError(msg)
    if candidate.version_code < installed.version_code:
        msg = (
            f"{release.tag} is older than the {installed.version_name} already offered; "
            "nothing was installed"
        )
        raise ReleaseError(msg)
