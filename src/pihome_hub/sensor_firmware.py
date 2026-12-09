"""The sensor-node's firmware, kept on the hub for the sensor to update itself from.

The sensor asks ``/v1/sensors/firmware`` with its sensor key, compares the version
there with the one it runs, and when it is behind downloads
``/v1/sensors/firmware.bin`` and flashes it over the air. Nothing is offered until
the operator installs an image with ``pihome-hub-admin firmware install`` or
``firmware update``.

An image is accepted only if it is an ESP32 app image whose ``esp_app_desc_t``
names ``pihome-sensor-node``: that description is where the version and project the
sensor compares come from, read out of the image itself rather than from its file
name. Whether the image boots is the sensor's to find out; its bootloader rolls back
an image that does not.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pihome_hub.offered_file import OfferedFile, replace_atomically, sha256_of

#: The project the sensor-node's images name in their app description.
PROJECT: Final = "pihome-sensor-node"

#: What the firmware is served as. The sensor checks the bytes, not the type.
FIRMWARE_MEDIA_TYPE: Final = "application/octet-stream"

#: ``esp_image_header_t`` starts with this byte.
_IMAGE_MAGIC: Final = 0xE9
#: ``esp_image_header_t`` is 24 bytes, then the first ``esp_image_segment_header_t``:
#: load address and data length, two little-endian u32.
_SEGMENT_HEADER: Final = struct.Struct("<II")
_SEGMENT_HEADER_OFFSET: Final = 24
#: The first segment's data, which begins with ``esp_app_desc_t``.
_APP_DESC_OFFSET: Final = _SEGMENT_HEADER_OFFSET + _SEGMENT_HEADER.size
_APP_DESC_MAGIC: Final = 0xABCD5432
#: magic, secure_version, reserv1[2], version[32], project_name[32], time[16],
#: date[16], idf_ver[32], app_elf_sha256[32]: as far as the hub reads.
_APP_DESC: Final = struct.Struct("<II8s32s32s16s16s32s32s")

_SEMVER: Final = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


class NotFirmwareError(Exception):
    """A file that is not the sensor-node's firmware, refused before it replaces one that is."""


@dataclass(frozen=True)
class FirmwareFile:
    """The image this hub offers, as a sensor can check it."""

    version: str
    project: str
    sha256: str
    size: int


def read_app_description(path: Path) -> tuple[str, str]:
    """The version and project name an ESP32 app image describes itself with.

    Raises :class:`NotFirmwareError` for anything that is not such an image.
    """
    if not path.is_file():
        msg = f"{path} is not a file"
        raise NotFirmwareError(msg)
    with path.open("rb") as reading:
        head = reading.read(_APP_DESC_OFFSET + _APP_DESC.size)
    if len(head) < _APP_DESC_OFFSET + _APP_DESC.size or head[0] != _IMAGE_MAGIC:
        msg = f"{path} is not an ESP32 app image"
        raise NotFirmwareError(msg)
    segments = head[1]
    _, length = _SEGMENT_HEADER.unpack_from(head, _SEGMENT_HEADER_OFFSET)
    if segments == 0 or length < _APP_DESC.size:
        msg = f"{path} is not an ESP32 app image: its first segment holds no app description"
        raise NotFirmwareError(msg)
    magic, _, _, version, project, *_ = _APP_DESC.unpack_from(head, _APP_DESC_OFFSET)
    if magic != _APP_DESC_MAGIC:
        msg = f"{path} is not an ESP32 app image: it has no app description"
        raise NotFirmwareError(msg)
    return _text(version, path, "version"), _text(project, path, "project name")


def _text(field: bytes, path: Path, name: str) -> str:
    try:
        value = field.split(b"\0", 1)[0].decode("ascii")
    except UnicodeDecodeError as exc:
        msg = f"{path} has an unreadable {name} in its app description"
        raise NotFirmwareError(msg) from exc
    if not value.isprintable() or not value:
        msg = f"{path} has no {name} in its app description"
        raise NotFirmwareError(msg)
    return value


def check_firmware(path: Path) -> tuple[str, str]:
    """Refuse anything but the sensor-node's firmware, so a sensor is never offered it."""
    version, project = read_app_description(path)
    if project != PROJECT:
        msg = f"{path} is firmware for {project!r}, not {PROJECT!r}"
        raise NotFirmwareError(msg)
    return version, project


def install_firmware(source: Path, target: Path) -> FirmwareFile:
    """Put ``source`` where the hub serves the firmware from, replacing what was there.

    Written beside the target and renamed over it, so a sensor downloading while
    this runs gets the old image or the new one, never half of one.
    """
    check_firmware(source)
    replace_atomically(source, target)
    return _describe(target)


def _describe(path: Path) -> FirmwareFile:
    version, project = check_firmware(path)
    return FirmwareFile(
        version=version,
        project=project,
        sha256=sha256_of(path),
        size=path.stat().st_size,
    )


def _describe_if_firmware(path: Path) -> FirmwareFile | None:
    try:
        return _describe(path)
    except NotFirmwareError:
        return None


def version_key(version: str) -> tuple[int, int, int] | None:
    """``MAJOR.MINOR.PATCH``, optionally after a ``v``, as integers to compare; else None."""
    found = _SEMVER.fullmatch(version)
    if found is None:
        return None
    major, minor, patch = (int(part) for part in found.groups())
    return major, minor, patch


class SensorFirmware(OfferedFile[FirmwareFile]):
    """The image at ``path``, if there is one, for the routes that offer it.

    A file there that is not the sensor-node's firmware is not offered: only
    ``install_firmware`` should put one there, and it checks.
    """

    def __init__(self, path: Path) -> None:
        super().__init__(path, _describe_if_firmware)
