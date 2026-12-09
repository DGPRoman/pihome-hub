"""The version an APK declares, read from its compiled manifest.

An APK's ``AndroidManifest.xml`` is not XML but Android's binary form of it: a
string pool, then one chunk per element. Only the root ``<manifest>`` element is
wanted, and only two of its attributes, so this reads that much and no more rather
than taking on a dependency that parses all of it.

Attributes are matched by their framework resource id, which a release build keeps
even when a shrinker renames the strings, and by name as a fallback.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Final

_XML: Final = 0x0003
_STRING_POOL: Final = 0x0001
_RESOURCE_MAP: Final = 0x0180
_START_ELEMENT: Final = 0x0102

_UTF8: Final = 1 << 8
_NO_INDEX: Final = 0xFFFFFFFF

_TYPE_STRING: Final = 0x03
_TYPE_INT_DEC: Final = 0x10
_TYPE_INT_HEX: Final = 0x11

#: android:versionCode and android:versionName, as the framework numbers them.
_VERSION_CODE_ID: Final = 0x0101021B
_VERSION_NAME_ID: Final = 0x0101021C


class ManifestError(ValueError):
    """The bytes are not a binary manifest this reader understands."""


@dataclass(frozen=True)
class ManifestVersion:
    code: int | None
    name: str | None


def read_version(data: bytes) -> ManifestVersion:
    """``versionCode`` and ``versionName`` of the manifest in ``data``.

    Raises :class:`ManifestError` when the bytes are not a binary manifest. Either
    value is None when the manifest does not declare it.
    """
    try:
        return _read(data)
    except (struct.error, IndexError, UnicodeDecodeError) as exc:
        msg = "the manifest is cut short or malformed"
        raise ManifestError(msg) from exc


def _read(data: bytes) -> ManifestVersion:
    kind, header_size, _ = struct.unpack_from("<HHI", data, 0)
    if kind != _XML:
        msg = "not a binary Android manifest"
        raise ManifestError(msg)

    strings: list[str] = []
    resource_ids: list[int] = []
    offset = header_size
    while offset + 8 <= len(data):
        kind, header_size, size = struct.unpack_from("<HHI", data, offset)
        if size < 8:  # noqa: PLR2004 - a chunk header is eight bytes
            msg = "a chunk claims to be shorter than its own header"
            raise ManifestError(msg)
        if kind == _STRING_POOL:
            strings = _string_pool(data, offset)
        elif kind == _RESOURCE_MAP:
            count = (size - header_size) // 4
            resource_ids = list(struct.unpack_from(f"<{count}I", data, offset + header_size))
        elif kind == _START_ELEMENT:
            # The first element is <manifest>: nothing after it is needed.
            return _manifest_attributes(data, offset, header_size, strings, resource_ids)
        offset += size
    msg = "the manifest has no elements"
    raise ManifestError(msg)


def _string_pool(data: bytes, start: int) -> list[str]:
    count, _, flags, strings_start, _ = struct.unpack_from("<IIIII", data, start + 8)
    offsets = struct.unpack_from(f"<{count}I", data, start + 28)
    base = start + strings_start
    decode = _utf8_string if flags & _UTF8 else _utf16_string
    return [decode(data, base + offset) for offset in offsets]


def _utf8_string(data: bytes, at: int) -> str:
    _, at = _utf8_length(data, at)  # the length in UTF-16 units, which is not needed
    length, at = _utf8_length(data, at)
    return data[at : at + length].decode("utf-8")


def _utf8_length(data: bytes, at: int) -> tuple[int, int]:
    first = data[at]
    if first & 0x80:
        return ((first & 0x7F) << 8) | data[at + 1], at + 2
    return first, at + 1


def _utf16_string(data: bytes, at: int) -> str:
    (first,) = struct.unpack_from("<H", data, at)
    if first & 0x8000:
        (second,) = struct.unpack_from("<H", data, at + 2)
        length, at = ((first & 0x7FFF) << 16) | second, at + 4
    else:
        length, at = first, at + 2
    return data[at : at + length * 2].decode("utf-16-le")


def _manifest_attributes(
    data: bytes, start: int, header_size: int, strings: list[str], resource_ids: list[int]
) -> ManifestVersion:
    attributes_at, attribute_size, count = struct.unpack_from("<HHH", data, start + header_size + 8)
    code: int | None = None
    name: str | None = None
    for index in range(count):
        at = start + header_size + attributes_at + index * attribute_size
        _, name_index, raw, _, _, value_type, value = struct.unpack_from("<IIIHBBI", data, at)
        resource_id = resource_ids[name_index] if name_index < len(resource_ids) else None
        attribute = strings[name_index] if name_index < len(strings) else ""

        if resource_id == _VERSION_CODE_ID or (resource_id is None and attribute == "versionCode"):
            if value_type in {_TYPE_INT_DEC, _TYPE_INT_HEX}:
                code = value
        elif resource_id == _VERSION_NAME_ID or (
            resource_id is None and attribute == "versionName"
        ):
            if raw != _NO_INDEX:
                name = strings[raw]
            elif value_type == _TYPE_STRING:
                name = strings[value]
    return ManifestVersion(code=code, name=name)
