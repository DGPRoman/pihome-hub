"""ESP32 app images for tests: a header, one segment, and the app description it opens with.

Laid out as ESP-IDF lays them out, as far as the hub reads: the 24-byte
``esp_image_header_t``, an ``esp_image_segment_header_t``, then ``esp_app_desc_t``.
Not a program; nothing would boot it.
"""

from __future__ import annotations

import struct
from pathlib import Path

IMAGE_MAGIC = 0xE9
APP_DESC_MAGIC = 0xABCD5432


def esp_image(
    version: str = "0.2.0",
    project: str = "pihome-sensor-node",
    *,
    code: bytes = b"\x00" * 4096,
    image_magic: int = IMAGE_MAGIC,
    desc_magic: int = APP_DESC_MAGIC,
    segments: int = 1,
) -> bytes:
    desc = struct.pack(
        "<II8s32s32s16s16s32s32s",
        desc_magic,
        0,
        b"",
        version.encode(),
        project.encode(),
        b"12:00:00",
        b"Dec  9 2026",
        b"v5.5.5",
        bytes(32),
    )
    # esp_app_desc_t is 256 bytes: the rest is reserved, and zero.
    segment = desc.ljust(256, b"\0") + code
    header = struct.pack("<BBBBI16x", image_magic, segments, 2, 0x20, 0x400D0000)
    segment_header = struct.pack("<II", 0x3F400020, len(segment))
    return header + segment_header + segment


def write_image(path: Path, image: bytes | None = None) -> Path:
    path.write_bytes(esp_image() if image is None else image)
    return path
