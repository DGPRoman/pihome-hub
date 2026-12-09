"""The sensor-node's firmware, for a sensor updating itself over the air.

Behind the sensor key, the one the sensor already pushes its readings with, and
nothing else: the firmware is open source, so the key guards nothing secret, but
these routes are for sensors and answer nobody else. Both answer ``404`` until an
operator installs an image.

Registered before the sensor read routes. ``/v1/sensors/{device_id}`` would
otherwise take ``/v1/sensors/firmware`` for a device and ask for the relay key.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from pihome_hub.security import SensorKeyRequired
from pihome_hub.sensor_firmware import FIRMWARE_MEDIA_TYPE, FirmwareFile, SensorFirmware

_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"description": "Missing or invalid API key"},
    404: {"description": "No firmware has been installed on this hub"},
    429: {"description": "Too many failed authentication attempts"},
}

router = APIRouter(
    prefix="/v1/sensors",
    tags=["sensors"],
    dependencies=[SensorKeyRequired],
    responses=_RESPONSES,
)

_NONE = "This hub offers no sensor firmware. Install it with pihome-hub-admin firmware update"


class SensorFirmwareResponse(BaseModel):
    """What a sensor needs to decide whether to update, and to check what it got."""

    model_config = ConfigDict(frozen=True)

    version: str = Field(description="The image's version, from its app description, e.g. 0.2.0")
    project: str = Field(description="The project the image was built for: pihome-sensor-node")
    sha256: str = Field(description="SHA-256 of the image, in lowercase hex")
    size: int = Field(description="Size of the image in bytes")


def _offered(request: Request) -> tuple[SensorFirmware, FirmwareFile]:
    firmware: SensorFirmware = request.app.state.sensor_firmware
    found = firmware.describe()
    if found is None:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail=_NONE)
    return firmware, found


@router.get("/firmware", summary="Which firmware this hub offers sensors")
def describe_sensor_firmware(request: Request) -> SensorFirmwareResponse:
    _, found = _offered(request)
    return SensorFirmwareResponse(
        version=found.version, project=found.project, sha256=found.sha256, size=found.size
    )


@router.get(
    "/firmware.bin",
    summary="Download the firmware",
    response_class=FileResponse,
)
def download_sensor_firmware(request: Request) -> FileResponse:
    firmware, _ = _offered(request)
    return FileResponse(
        firmware.path,
        media_type=FIRMWARE_MEDIA_TYPE,
        filename="sensor-firmware.bin",
        headers={"Cache-Control": "no-cache"},
    )
