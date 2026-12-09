"""Compiled ``AndroidManifest.xml`` for tests: as small as Android's format allows.

Just the parts the hub reads: a string pool, optionally a resource map, and the
``<manifest>`` element with its version attributes.
"""

from __future__ import annotations

import struct

_NONE = 0xFFFFFFFF
VERSION_CODE_ID = 0x0101021B
VERSION_NAME_ID = 0x0101021C


def _pad(data: bytes) -> bytes:
    return data + b"\0" * (-len(data) % 4)


def _string_pool(strings: list[str], *, utf8: bool) -> bytes:
    encoded: list[bytes] = []
    for text in strings:
        if utf8:
            raw = text.encode("utf-8")
            encoded.append(bytes([len(text), len(raw)]) + raw + b"\0")
        else:
            encoded.append(struct.pack("<H", len(text)) + text.encode("utf-16-le") + b"\0\0")
    offsets, position = [], 0
    for item in encoded:
        offsets.append(position)
        position += len(item)
    body = _pad(b"".join(encoded))
    header_size = 28
    strings_start = header_size + 4 * len(strings)
    size = strings_start + len(body)
    flags = 1 << 8 if utf8 else 0
    header = struct.pack(
        "<HHIIIIII", 0x0001, header_size, size, len(strings), 0, flags, strings_start, 0
    )
    return header + struct.pack(f"<{len(offsets)}I", *offsets) + body


def manifest(
    version_code: int | None = 4000,
    version_name: str | None = "0.4.0",
    *,
    utf8: bool = True,
    resource_map: bool = True,
) -> bytes:
    strings = ["versionCode", "versionName", "manifest", version_name or ""]
    chunks = [_string_pool(strings, utf8=utf8)]
    if resource_map:
        ids = (VERSION_CODE_ID, VERSION_NAME_ID)
        chunks.append(struct.pack("<HHI2I", 0x0180, 8, 16, *ids))

    attributes: list[bytes] = []
    if version_code is not None:
        attributes.append(struct.pack("<IIIHBBI", _NONE, 0, _NONE, 8, 0, 0x10, version_code))
    if version_name is not None:
        attributes.append(struct.pack("<IIIHBBI", _NONE, 1, 3, 8, 0, 0x03, 3))
    element_body = struct.pack("<IIHHHHHH", _NONE, 2, 20, 20, len(attributes), 0, 0, 0)
    element = b"".join([element_body, *attributes])
    chunks.append(struct.pack("<HHIII", 0x0102, 16, 16 + len(element), 1, _NONE) + element)

    body = b"".join(chunks)
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body
