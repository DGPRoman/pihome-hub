"""Server-sent events: the house as it changes, for a client that has it open.

One stream per open screen. It starts with the whole house — every relay, every
sensor — so a client that connects, or reconnects after its phone slept, needs no
separate read to catch up. After that it sends only what changed:

``relays``
    Every relay, as ``GET /v1/relays`` returns them. Sent whole because a change to
    one relay's switch, hold or state is rarely alone, and the list is short.
``sensors``
    Every sensor, as ``GET /v1/sensors`` returns them. Only at the start.
``sensor``
    One sensor, as ``GET /v1/sensors/{id}`` returns it, after it reported.

A comment line every :data:`KEEPALIVE_SECONDS` keeps proxies from closing an idle
stream and lets the client tell a quiet house from a dead connection. The stream
ends after :data:`MAX_STREAM_SECONDS`, and the client reconnects: that is when its
session is checked again, so signing out or losing a role reaches open streams too.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from pihome_hub.api.v1.relays import relay_collection
from pihome_hub.api.v1.schemas import SensorCollection
from pihome_hub.live import (
    RELAYS_TOPIC,
    SENSOR_TOPIC_PREFIX,
    LiveEvents,
    TooManySubscribersError,
)
from pihome_hub.security import ViewerRequired
from pihome_hub.sensors import SensorStore, UnknownDeviceError

logger = logging.getLogger(__name__)

KEEPALIVE_SECONDS: Final = 15.0
MAX_STREAM_SECONDS: Final = 30 * 60.0
#: How long a client should wait before reconnecting after the stream ends.
RETRY_MILLISECONDS: Final = 3000

router = APIRouter(
    prefix="/v1/events",
    tags=["events"],
    dependencies=[ViewerRequired],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "The account is not allowed to do that"},
        429: {"description": "Too many failed authentication attempts"},
        503: {"description": "Too many streams are open, or the hub is shutting down"},
    },
)


def _frame(event: str, body: BaseModel) -> str:
    return f"event: {event}\ndata: {body.model_dump_json()}\n\n"


def _render(app_state: Any, topic: str) -> str | None:  # noqa: ANN401 - Starlette's State
    if topic == RELAYS_TOPIC:
        return _frame(
            "relays",
            relay_collection(
                app_state.relays, app_state.automation, getattr(app_state, "timers", None)
            ),
        )
    if topic.startswith(SENSOR_TOPIC_PREFIX):
        store: SensorStore = app_state.sensors
        try:
            return _frame("sensor", store.snapshot(topic.removeprefix(SENSOR_TOPIC_PREFIX)))
        except UnknownDeviceError:
            return None
    return None


async def event_stream(
    app_state: Any,  # noqa: ANN401 - Starlette's State
    live: LiveEvents,
    *,
    keepalive_seconds: float = KEEPALIVE_SECONDS,
    max_seconds: float = MAX_STREAM_SECONDS,
) -> AsyncGenerator[str]:
    """The stream body. Separate from the route so it can be driven without HTTP.

    Subscribes as its first step rather than taking a subscription from the route:
    a client that disconnects before the body starts would otherwise leave a slot
    taken for good, because a generator that never started never runs its cleanup.
    """
    deadline = time.monotonic() + max_seconds
    try:
        subscriber = live.subscribe()
    except TooManySubscribersError:
        return
    try:
        yield f"retry: {RETRY_MILLISECONDS}\n\n"
        # Anything that changes while the opening state is being rendered is already
        # pending on the subscriber, so it is sent again below rather than lost.
        relays = _render(app_state, RELAYS_TOPIC)
        if relays is not None:
            yield relays
        store: SensorStore = app_state.sensors
        yield _frame("sensors", SensorCollection(sensors=store.snapshots()))

        # close() sets the wake event too, so a closed subscriber is seen below.
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(
                    subscriber.wake.wait(), timeout=min(keepalive_seconds, remaining)
                )
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if subscriber.closed:
                return
            # Relays first: a rule that fired on motion is the change a person is
            # looking for, and it should not wait behind the reading that caused it.
            for topic in sorted(subscriber.take(), key=lambda t: (t != RELAYS_TOPIC, t)):
                frame = _render(app_state, topic)
                if frame is not None:
                    yield frame
    finally:
        live.unsubscribe(subscriber)


@router.get(
    "",
    summary="Stream changes to relays and sensors",
    response_class=StreamingResponse,
    response_model=None,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def stream_events(request: Request) -> StreamingResponse | JSONResponse:
    live: LiveEvents | None = getattr(request.app.state, "live", None)
    if live is None:
        return JSONResponse(status_code=503, content={"detail": "Live events are not running."})
    if not live.has_room():
        logger.warning("event stream refused", extra={"open": live.subscriber_count})
        return JSONResponse(status_code=503, content={"detail": "Too many open streams."})
    return StreamingResponse(
        # Read at call time, not bound as defaults, so they can be shortened in tests.
        event_stream(
            request.app.state,
            live,
            keepalive_seconds=KEEPALIVE_SECONDS,
            max_seconds=MAX_STREAM_SECONDS,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Tells a buffering proxy to pass each event on as it is written.
            "X-Accel-Buffering": "no",
        },
    )
