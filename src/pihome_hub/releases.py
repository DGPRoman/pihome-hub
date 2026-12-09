"""Keeping a file the hub offers at the latest GitHub release of the project behind it.

The Android app and the sensor firmware are both kept this way: the hub asks GitHub
for the latest release of their repository and, when it is not the version already
offered, downloads the one asset that matches, checks it against the SHA-256
published beside it as ``<asset>.sha256``, and installs it as the matching admin
``install`` command would. A :class:`Channel` says which asset, how to read its
version, and what counts as going backwards.

The hub reaches out, and nothing reaches in: no port is opened for this and no key
is kept. A release that has been tampered with on the way, or that GitHub serves
wrong, fails the checksum.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Final, Generic, TypeVar

import httpx2

_API: Final = "https://api.github.com"
_TIMEOUT: Final = httpx2.Timeout(30.0, connect=10.0)
_HEADERS: Final = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "pihome-hub",
    "X-GitHub-Api-Version": "2022-11-28",
}
_SHA256: Final = re.compile(r"\b([0-9a-fA-F]{64})\b")

#: What the offered file is described as: an APK's version, a firmware image's.
F = TypeVar("F")


class ReleaseError(Exception):
    """The latest release could not be fetched, or is not one to install."""


class Outcome(StrEnum):
    INSTALLED = "installed"
    CURRENT = "current"


@dataclass(frozen=True)
class Release:
    tag: str
    asset_name: str
    asset_url: str
    checksum_url: str

    @property
    def version_name(self) -> str:
        return self.tag.removeprefix("v")


@dataclass(frozen=True)
class Channel(Generic[F]):
    """One kind of file the hub keeps current, and what is particular to it."""

    #: What the file is called in messages, such as "APK".
    what: str
    #: A glob the release's one asset of this kind matches, such as ``*.apk``.
    asset: str
    #: The file installed at a path, or None while there is none.
    describe: Callable[[Path], F | None]
    #: Check a downloaded file and put it in place, replacing what was there.
    install: Callable[[Path, Path], F]
    #: The installed file's version, comparable with a release tag without its ``v``.
    version: Callable[[F], str | None]
    #: Raise :class:`ReleaseError` when the download would replace a newer file.
    refuse_a_downgrade: Callable[[Path, F | None, Release], None]


@dataclass(frozen=True)
class UpdateResult(Generic[F]):
    outcome: Outcome
    release: Release
    file: F

    @property
    def app(self) -> F:
        """The file, by the name the Android app's update has always given it."""
        return self.file


def latest_release(client: httpx2.Client, repository: str, channel: Channel[F]) -> Release:
    response = _get(client, f"{_API}/repos/{repository}/releases/latest")
    body: dict[str, Any] = response.json()
    tag = str(body.get("tag_name", ""))
    assets = {
        str(asset.get("name")): str(asset.get("browser_download_url"))
        for asset in body.get("assets", [])
    }
    matching = sorted(name for name in assets if fnmatchcase(name, channel.asset))
    if not tag or len(matching) != 1:
        msg = (
            f"the latest release of {repository} ({tag or 'untagged'}) has no single "
            f"{channel.what} matching {channel.asset}"
        )
        raise ReleaseError(msg)
    name = matching[0]
    checksum = f"{name}.sha256"
    if checksum not in assets:
        msg = f"{tag} publishes no {checksum}, so its {channel.what} cannot be checked"
        raise ReleaseError(msg)
    return Release(tag=tag, asset_name=name, asset_url=assets[name], checksum_url=assets[checksum])


def update(
    channel: Channel[F],
    target: Path,
    *,
    repository: str,
    client_factory: Callable[[], httpx2.Client] | None = None,
) -> UpdateResult[F]:
    """Install the latest release at ``target`` unless it is already the one there."""
    factory = client_factory or client
    with factory() as session:
        release = latest_release(session, repository, channel)
        installed = channel.describe(target)
        if installed is not None and channel.version(installed) == release.version_name:
            return UpdateResult(Outcome.CURRENT, release, installed)

        expected = _expected_checksum(_get(session, release.checksum_url).text, release)
        target.parent.mkdir(parents=True, exist_ok=True)
        download = target.with_name(f".{target.name}.download")
        try:
            actual = _download(session, release.asset_url, download)
            if actual != expected:
                msg = (
                    f"{release.asset_name} does not match its published SHA-256 "
                    f"(got {actual}, expected {expected}); nothing was installed"
                )
                raise ReleaseError(msg)
            channel.refuse_a_downgrade(download, installed, release)
            found = channel.install(download, target)
        finally:
            download.unlink(missing_ok=True)
    return UpdateResult(Outcome.INSTALLED, release, found)


def client() -> httpx2.Client:
    return httpx2.Client(headers=_HEADERS, timeout=_TIMEOUT, follow_redirects=True)


def _get(session: httpx2.Client, url: str) -> httpx2.Response:
    try:
        response = session.get(url)
        response.raise_for_status()
    except httpx2.HTTPError as exc:
        msg = f"could not fetch {url}: {exc}"
        raise ReleaseError(msg) from exc
    return response


def _expected_checksum(text: str, release: Release) -> str:
    found = _SHA256.search(text)
    if found is None:
        msg = f"{release.asset_name}.sha256 holds no SHA-256"
        raise ReleaseError(msg)
    return found.group(1).lower()


def _download(session: httpx2.Client, url: str, to: Path) -> str:
    digest = hashlib.sha256()
    try:
        with session.stream("GET", url) as response, to.open("wb") as writing:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                digest.update(chunk)
                writing.write(chunk)
    except httpx2.HTTPError as exc:
        msg = f"could not download {url}: {exc}"
        raise ReleaseError(msg) from exc
    return digest.hexdigest()
