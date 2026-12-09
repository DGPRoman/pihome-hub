"""Keeping the hub's copy of the sensor-node's firmware at the latest release.

``pihome-hub-admin firmware update`` runs this, by hand or from the daily update
timer. The fetching, checking and installing are :mod:`pihome_hub.releases`; what is
particular to the firmware is here: its one asset is ``pihome-sensor-node-*.bin``,
and its version, read from the image, is ``MAJOR.MINOR.PATCH`` and never goes back.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2

from pihome_hub import releases
from pihome_hub.releases import Release, ReleaseError, UpdateResult
from pihome_hub.sensor_firmware import (
    PROJECT,
    FirmwareFile,
    SensorFirmware,
    check_firmware,
    install_firmware,
    version_key,
)

__all__ = ["FIRMWARE", "REPOSITORY", "ReleaseError", "UpdateResult", "update"]

#: The repository the firmware is released from.
REPOSITORY: Final = f"DGPRoman/{PROJECT}"

#: Looked up when an update runs, so a test can hand it a fake GitHub.
_client = releases.client


def _refuse_a_downgrade(download: Path, installed: FirmwareFile | None, release: Release) -> None:
    """A sensor told an older image is on offer would flash it, so never offer one."""
    candidate, _ = check_firmware(download)
    if installed is None:
        return
    offered = version_key(installed.version)
    if offered is None:
        # Nothing to compare with: an image installed by hand with another scheme.
        return
    new = version_key(candidate)
    if new is None:
        msg = f"{release.asset_name} has version {candidate!r}, which is not MAJOR.MINOR.PATCH"
        raise ReleaseError(msg)
    if new < offered:
        msg = (
            f"{release.tag} is older than the {installed.version} already offered; "
            "nothing was installed"
        )
        raise ReleaseError(msg)


FIRMWARE: Final = releases.Channel[FirmwareFile](
    what="firmware image",
    asset=f"{PROJECT}-*.bin",
    describe=lambda path: SensorFirmware(path).describe(),
    install=install_firmware,
    version=lambda firmware: firmware.version.removeprefix("v"),
    refuse_a_downgrade=_refuse_a_downgrade,
)


def update(
    target: Path,
    *,
    repository: str = REPOSITORY,
    client_factory: Callable[[], httpx2.Client] | None = None,
) -> UpdateResult[FirmwareFile]:
    """Install the latest release at ``target`` unless it is already the one there."""
    return releases.update(
        FIRMWARE, target, repository=repository, client_factory=client_factory or _client
    )
