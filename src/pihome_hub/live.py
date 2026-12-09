"""Tells open clients that something in the house changed.

The relay service, the sensor store and the automation engine each say *what*
changed — a topic, never a payload — and every open event stream is woken to
render that topic afresh from the current state. Rendering at send time rather
than at notify time is the point: a stream that fell behind sends the house as it
is now, once, instead of replaying every intermediate state it missed.

Topics are plain strings: ``"relays"`` for anything in the relay representation
(state, automation switch, hold), and ``"sensor:<device id>"`` for one device.

Notifiers run on the event loop and in Starlette's threadpool alike, so
:meth:`LiveEvents.notify` is thread-safe and never blocks: it schedules the
fan-out on the loop and returns.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

RELAYS_TOPIC = "relays"
SENSOR_TOPIC_PREFIX = "sensor:"


def sensor_topic(device_id: str) -> str:
    return f"{SENSOR_TOPIC_PREFIX}{device_id}"


class TooManySubscribersError(RuntimeError):
    """Every stream slot is taken. Each one holds a connection open, so they are counted."""


@dataclass(eq=False)
class Subscriber:
    """One open stream. Touched only on the event loop."""

    #: Topics changed since the stream last sent. A set, so a burst of changes to one
    #: thing costs one event however long the stream took to get round to it.
    pending: set[str] = field(default_factory=set)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False

    def take(self) -> set[str]:
        topics, self.pending = self.pending, set()
        self.wake.clear()
        return topics


class LiveEvents:
    """Fan-out from the parts of the hub that change to every open event stream."""

    def __init__(self, *, max_subscribers: int = 32) -> None:
        self._max = max_subscribers
        self._subscribers: set[Subscriber] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        #: Guards ``_loop`` and ``_closed``, which notify() reads from other threads.
        self._lock = threading.Lock()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        """Attach to the loop the streams run on. Called once, by the lifespan."""
        with self._lock:
            self._loop = loop

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def notify(self, topic: str) -> None:
        """Mark ``topic`` changed for every stream. Safe from any thread; never raises."""
        with self._lock:
            loop = None if self._closed else self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._dispatch, topic)
        except RuntimeError:
            # The loop has already closed: the process is on its way out, and there is
            # nobody left to tell.
            logger.debug("change not announced: the event loop is closed", extra={"topic": topic})

    def _dispatch(self, topic: str) -> None:
        for subscriber in self._subscribers:
            subscriber.pending.add(topic)
            subscriber.wake.set()

    def subscribe(self) -> Subscriber:
        """Open a stream slot. Call on the event loop; pair with :meth:`unsubscribe`."""
        if self.closed:
            msg = "the hub is shutting down"
            raise TooManySubscribersError(msg)
        if len(self._subscribers) >= self._max:
            msg = f"{self._max} event streams are already open"
            raise TooManySubscribersError(msg)
        subscriber = Subscriber()
        self._subscribers.add(subscriber)
        return subscriber

    def has_room(self) -> bool:
        """Whether :meth:`subscribe` would succeed now. Advisory: it does not reserve."""
        return not self.closed and len(self._subscribers) < self._max

    def unsubscribe(self, subscriber: Subscriber) -> None:
        self._subscribers.discard(subscriber)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def close(self) -> None:
        """End every stream and refuse new ones. Call on the event loop."""
        with self._lock:
            self._closed = True
        for subscriber in self._subscribers:
            subscriber.closed = True
            subscriber.wake.set()
