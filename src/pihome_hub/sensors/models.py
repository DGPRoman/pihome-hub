"""Sensor configuration, incoming readings, and stored device state."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

_ID_PATTERN: Final = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

#: Ids a route under ``/v1/sensors`` already answers to: a device by that name could
#: never be read back.
_RESERVED_IDS: Final = frozenset({"firmware"})

#: Plausible bounds for a domestic environment sensor. Values outside these are a
#: broken probe or a wiring fault, and recording them would poison the readings a
#: human looks at to decide whether the heating is working.
_MIN_TEMPERATURE_C: Final = -50.0
_MAX_TEMPERATURE_C: Final = 80.0

DEFAULT_STALE_AFTER_SECONDS: Final = 300.0


class SensorDevice(BaseModel):
    """A sensor this service will accept readings from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=100)
    #: How long a reading stays trustworthy. Past this the device is reported as
    #: stale rather than silently serving an old value as if it were current.
    stale_after_seconds: Annotated[float, Field(gt=0)] = DEFAULT_STALE_AFTER_SECONDS

    @model_validator(mode="after")
    def _id_is_a_slug(self) -> Self:
        if not _ID_PATTERN.fullmatch(self.id):
            msg = (
                f"id {self.id!r} must be lowercase letters, digits and single hyphens, "
                "e.g. 'porch-motion'"
            )
            raise ValueError(msg)
        if self.id in _RESERVED_IDS:
            msg = f"id {self.id!r} is reserved: /v1/sensors/{self.id} is another route"
            raise ValueError(msg)
        return self


class SensorReading(BaseModel):
    """One push from a device. Every field is optional; at least one is required.

    A device may report several quantities in a single request, which matters for
    battery-powered firmware where each extra HTTP round trip costs charge.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Strict: only a JSON boolean. Pydantic would otherwise read "yes" and 1 as
    #: true, and motion is what decides whether a light comes on.
    motion: StrictBool | None = None
    temperature: Annotated[float, Field(ge=_MIN_TEMPERATURE_C, le=_MAX_TEMPERATURE_C)] | None = None
    humidity: Annotated[float, Field(ge=0.0, le=100.0)] | None = None

    @model_validator(mode="after")
    def _at_least_one_value(self) -> Self:
        if self.motion is None and self.temperature is None and self.humidity is None:
            msg = "a reading must carry at least one of: motion, temperature, humidity"
            raise ValueError(msg)
        return self

    @property
    def has_climate(self) -> bool:
        return self.temperature is not None or self.humidity is not None


class DeviceSnapshot(BaseModel):
    """Everything known about one device, as served by the API.

    Timestamps are per quantity: a device that reports motion every few seconds and
    temperature every few minutes has two very different notions of "recent", and
    collapsing them into one ``last_updated`` would hide that.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    label: str
    #: True when nothing has arrived within the device's ``stale_after_seconds``.
    #: Reported rather than hidden, so a dead sensor looks dead instead of looking
    #: like a room that stopped moving.
    stale: bool
    #: The window ``stale`` was decided against, in seconds.
    #:
    #: Sent so a client can judge a single quantity for itself. ``stale`` is one
    #: flag for the whole device, decided from ``last_seen``, which is bumped by
    #: any reading — so a device pushing temperature every minute reports
    #: ``stale: false`` while its motion reading is hours old. Without the window
    #: a client has no sound way to tell that, because knowing the device is not
    #: stale bounds the window from below and not from above.
    stale_after_seconds: float
    last_seen: datetime | None = None
    motion: bool | None = None
    motion_updated_at: datetime | None = None
    #: When motion was last reported as seen. Unlike ``motion_updated_at``, which
    #: moves on every report including "no motion", this answers "when did
    #: something last move", and it survives a pulse too short for any client
    #: poll to catch. ``None`` until the first motion since the hub started.
    last_motion_at: datetime | None = None
    temperature: float | None = None
    humidity: float | None = None
    climate_updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RecordedReading:
    """The outcome of one :meth:`~pihome_hub.sensors.store.SensorStore.record` call.

    A plain dataclass rather than a model: nothing serialises it, and it is not
    part of the API surface.

    The snapshot alone cannot answer whether anything *changed*, and by the time a
    reading reaches the automation engine the store has already overwritten what
    came before it. Carrying the replaced value out of the store is the only point
    at which that information still exists.
    """

    snapshot: DeviceSnapshot
    #: Motion as the store held it immediately before this reading. ``None`` means
    #: the device had never reported motion, which is not the same as it having
    #: reported no motion.
    previous_motion: bool | None
