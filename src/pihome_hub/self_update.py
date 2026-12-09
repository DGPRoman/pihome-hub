"""Keeping the hub itself at its latest release, and stepping back when one fails.

``pihome-hub-admin hub update`` runs this, from the daily timer ``deploy/install.sh``
sets up, as root: it writes ``/opt/pihome-hub`` and restarts the unit. A release is a
``vX.Y.Z`` tag on ``main``. The checkout fetches it, switches to it and reinstalls the
virtualenv the way ``install.sh`` does: the locked, hashed dependencies, then the
package. It restarts ``pihome-hub.service`` and waits for ``/health``. A release that
does not come up healthy is undone: the previous commit, the virtualenv as it was
before, and another restart.

Why tags in the checkout rather than a wheel and a ``.sha256`` from GitHub's releases:
``/opt/pihome-hub`` already is a git checkout, ``install.sh`` installs from it, and the
lockfile the dependencies come from lives in it. A wheel would bring the package
without its lockfile and leave the checkout behind the code it runs. Git also checks
what it fetches more thoroughly than one published checksum could: every object is
named by its own hash, ``transfer.fsckObjects`` refuses a malformed one, and a tag that
was moved after it was fetched is refused rather than followed. A checksum published
on the same GitHub release would come over the same TLS connection from the same
place, and add nothing to either.

Only a tag that ``main`` contains is a release, so a tag pushed on some branch is never
installed, and only a newer one than the checkout already has: a checkout already at
or past the latest tag is current. Nothing here reads the keys in ``hub.env``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

#: Where ``deploy/install.sh`` puts the checkout, and the unit runs it from.
DEFAULT_ROOT: Final = Path("/opt/pihome-hub")
#: The unit restarted onto a new release.
UNIT: Final = "pihome-hub.service"
#: The hub's liveness probe, at the default ``PIHOME_PORT``.
DEFAULT_HEALTH_URL: Final = "http://127.0.0.1:5002/health"

REMOTE: Final = "origin"
BRANCH: Final = "main"

_TAG: Final = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
#: The virtualenv as it was before an update, kept until the new one proves healthy.
_BACKUP: Final = ".venv.previous"
#: The checkout's own name for main, so a fetch never touches a local branch.
_TRACKING: Final = f"refs/remotes/{REMOTE}/{BRANCH}"


class UpdateError(Exception):
    """The update could not be made, or was made and undone."""


class Outcome(StrEnum):
    INSTALLED = "installed"
    CURRENT = "current"
    NO_RELEASE = "no-release"
    HUB_NOT_RUNNING = "hub-not-running"


@dataclass(frozen=True)
class UpdateResult:
    outcome: Outcome
    #: The latest release on main, when there is one.
    tag: str | None = None
    #: The commit the checkout was at before.
    previous: str | None = None


class Host(Protocol):
    """What an update does outside the checkout: pip, systemd and the probe."""

    def install(self, root: Path, venv: Path) -> None: ...
    def is_active(self, unit: str) -> bool: ...
    def restart(self, unit: str) -> None: ...
    def healthy(self, url: str) -> bool: ...


def update(
    root: Path = DEFAULT_ROOT,
    *,
    host: Host | None = None,
    unit: str = UNIT,
    health_url: str = DEFAULT_HEALTH_URL,
) -> UpdateResult:
    """Bring the checkout at ``root`` to the latest release, or leave it as it was."""
    system = host or SystemdHost()
    _refuse_an_unusable_checkout(root)

    _git(
        root,
        "-c",
        "transfer.fsckObjects=true",
        "fetch",
        "--tags",
        "--no-recurse-submodules",
        REMOTE,
        f"+refs/heads/{BRANCH}:{_TRACKING}",
    )
    tag = latest_release(root)
    if tag is None:
        return UpdateResult(Outcome.NO_RELEASE)

    previous = _git(root, "rev-parse", "HEAD")
    if _contains(root, f"refs/tags/{tag}", "HEAD"):
        return UpdateResult(Outcome.CURRENT, tag, previous)
    # Without a running hub there is nothing to compare the new release against, and
    # starting one an operator stopped is not this command's decision.
    if not system.is_active(unit):
        return UpdateResult(Outcome.HUB_NOT_RUNNING, tag, previous)

    venv = root / ".venv"
    backup = root / _BACKUP
    _remove(backup)
    shutil.copytree(venv, backup, symlinks=True)
    try:
        _git(root, "checkout", "--quiet", "--detach", f"refs/tags/{tag}")
        system.install(root, venv)
    except (UpdateError, subprocess.CalledProcessError, OSError) as exc:
        # The hub was never restarted, so it is still running what it ran before.
        _restore(root, previous, venv, backup)
        msg = f"could not install {tag}, so nothing changed: {_describe(exc)}"
        raise UpdateError(msg) from exc

    if _restarted_healthy(system, unit, health_url):
        _remove(backup)
        return UpdateResult(Outcome.INSTALLED, tag, previous)

    _restore(root, previous, venv, backup)
    again = (
        "and it is healthy again"
        if _restarted_healthy(system, unit, health_url)
        else f"but it still fails the check: see journalctl -u {unit}"
    )
    msg = f"{tag} failed its health check at {health_url}; rolled back to {previous[:12]}, {again}"
    raise UpdateError(msg)


def _restarted_healthy(system: Host, unit: str, health_url: str) -> bool:
    try:
        system.restart(unit)
    except (subprocess.CalledProcessError, OSError):
        return False
    return system.healthy(health_url)


def latest_release(root: Path) -> str | None:
    """The newest ``vX.Y.Z`` tag that main contains, if there is one."""
    listed = _git(root, "tag", "--list", "--merged", _TRACKING, "v*").split()
    releases = [
        (tuple(int(n) for n in m.groups()), tag) for tag in listed if (m := _TAG.match(tag))
    ]
    return max(releases)[1] if releases else None


def lockfile_for(root: Path, venv: Path) -> Path:
    """The lockfile ``install.sh`` chose: the hardware one if gpiozero is installed."""
    hardware = any(venv.glob("lib/python*/site-packages/gpiozero-*.dist-info"))
    return root / "requirements" / ("rpi.txt" if hardware else "base.txt")


class SystemdHost:
    """The real thing, on a Pi, as root."""

    def __init__(self, *, timeout: float = 60.0, settle: int = 3, interval: float = 2.0) -> None:
        self._timeout = timeout
        self._settle = settle
        self._interval = interval

    def install(self, root: Path, venv: Path) -> None:
        pip = str(venv / "bin" / "pip")
        # As install.sh does: the lock with hashes, then the package without
        # dependencies, so pip cannot re-resolve what the lock pinned.
        lockfile = lockfile_for(root, venv)
        _run([pip, "install", "--quiet", "--require-hashes", "--requirement", str(lockfile)])
        _run([pip, "install", "--quiet", "--upgrade", "--no-deps", str(root)])

    def is_active(self, unit: str) -> bool:
        found = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit], check=False, capture_output=True
        )
        return found.returncode == 0

    def restart(self, unit: str) -> None:
        _run(["systemctl", "restart", unit])

    def healthy(self, url: str) -> bool:
        """Several answers in a row, so a hub that starts and then falls over fails."""
        deadline = time.monotonic() + self._timeout
        in_a_row = 0
        while time.monotonic() < deadline:
            in_a_row = in_a_row + 1 if _answers(url) else 0
            if in_a_row >= self._settle:
                return True
            time.sleep(self._interval)
        return False


def _answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 - a fixed http URL
            return bool(json.load(response).get("status") == "ok")
    except (OSError, ValueError):
        return False


def _refuse_an_unusable_checkout(root: Path) -> None:
    if not (root / ".git").exists() or not (root / ".venv").is_dir():
        msg = f"{root} is not a checkout with a .venv, as deploy/install.sh leaves it"
        raise UpdateError(msg)
    if not os.access(root, os.W_OK):
        msg = (
            f"{root} is not writable by this account. "
            "Run: sudo systemctl start pihome-hub-self-update.service"
        )
        raise UpdateError(msg)
    # A change made on the Pi by hand would be lost to a checkout, or block it.
    changed = _git(root, "status", "--porcelain", "--untracked-files=no")
    if changed:
        msg = f"{root} has local changes, which an update would discard:\n{changed}"
        raise UpdateError(msg)


def _restore(root: Path, previous: str, venv: Path, backup: Path) -> None:
    """The virtualenv first: it is what the hub runs, while the checkout only describes it."""
    failed = root / ".venv.failed"
    _remove(failed)
    venv.rename(failed)
    backup.rename(venv)
    _remove(failed)
    _git(root, "checkout", "--quiet", "--force", "--detach", previous)


def _contains(root: Path, ancestor: str, descendant: str) -> bool:
    found = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", ancestor, descendant],
        check=False,
        capture_output=True,
    )
    return found.returncode == 0


def _git(root: Path, *args: str) -> str:
    try:
        return _run(["git", "-C", str(root), *args])
    except subprocess.CalledProcessError as exc:
        verb = args[2] if args[0] == "-c" else args[0]
        msg = f"git {verb} failed: {_describe(exc)}"
        raise UpdateError(msg) from exc


def _run(command: Sequence[str]) -> str:
    done = subprocess.run(command, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _describe(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        said = (exc.stderr or exc.stdout or "").strip().splitlines()
        # git says what it refused on an "error:" or "! [rejected]" line, and then
        # sums up with a less useful "fatal:".
        telling = [line for line in said if re.search(r"error|rejected", line, re.IGNORECASE)]
        if telling or said:
            return (telling or said)[0 if telling else -1].strip()
        return f"exit status {exc.returncode}"
    return str(exc)
