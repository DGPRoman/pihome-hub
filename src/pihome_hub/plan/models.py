"""What a house plan is, and the limits on one."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

#: Place ids and area kinds. Applied with ``fullmatch``.
ID_PATTERN: Final = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")

MAX_AREAS: Final = 50
#: More than any house has relays and sensors.
MAX_PLACES: Final = 200
#: Columns and rows, each.
MIN_SIZE: Final = 4
MAX_SIZE: Final = 64
DEFAULT_COLUMNS: Final = 16
DEFAULT_ROWS: Final = 12
#: The largest integer a JavaScript client reads exactly.
MAX_REVISION: Final = 2**53 - 1


class PlaceKind(StrEnum):
    RELAY = "relay"
    SENSOR = "sensor"


@dataclass(frozen=True, slots=True)
class Area:
    """A rectangle of whole grid cells, from the top left."""

    kind: str
    label: str
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Place:
    """One item on the plan. ``x`` and ``y`` are fractions from the top left."""

    kind: PlaceKind
    id: str
    x: float
    y: float


@dataclass(frozen=True, slots=True)
class Plan:
    """The whole plan. Areas in drawing order, places by kind and id."""

    revision: int
    columns: int
    rows: int
    areas: tuple[Area, ...]
    places: tuple[Place, ...]


class PlanConflictError(Exception):
    """The plan was saved by somebody else since the caller read it."""
