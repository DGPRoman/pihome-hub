"""Switch-off deadlines a person sets: "on for ten minutes".

Unlike a rule's hold, a timer answers to nobody's trigger and ignores whether the
relay's automation is on. It ends early when the relay goes off by any hand, and a
later write through the API calls it off.

One task checks every deadline each tick, rather than a task per timer. The
deadlines are plain values under a lock, so any thread can set or drop one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import anyio.to_thread

from pihome_hub.relays import RelayService

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RelayTimers:
    """Switches relays off when a person's timer runs out."""

    def __init__(
        self,
        relays: RelayService,
        *,
        clock: Callable[[], datetime] = _utc_now,
        tick_seconds: float = 1.0,
    ) -> None:
        self._relays = relays
        self._clock = clock
        self._tick = tick_seconds
        #: Guards ``_ends`` and ``_listeners``.
        self._lock = threading.Lock()
        #: Held across a deadline check and the write it leads to, so a timer set
        #: in between is never switched off by the one it replaced.
        self._switching = threading.Lock()
        self._ends: dict[str, datetime] = {}
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Begin watching relays and deadlines. Call inside the running loop."""
        self._relays.add_listener(self._relays_changed)
        self._task = asyncio.get_running_loop().create_task(self._run(), name="pihome-relay-timers")

    async def aclose(self) -> None:
        self._relays.remove_listener(self._relays_changed)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` when a timer starts or is called off. Quick, must not raise."""
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _announce(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                logger.exception("a relay timer listener failed")

    def ends_at(self, relay_id: str) -> datetime | None:
        """When a timer will switch this relay off, or ``None`` if none is running."""
        with self._lock:
            return self._ends.get(relay_id)

    def turn_on_for(self, relay_id: str, seconds: float) -> None:
        """Switch a relay on and off again after ``seconds``. Raises for an unknown relay."""
        self._relays.config_for(relay_id)
        with self._switching:
            with self._lock:
                self._ends[relay_id] = self._clock() + timedelta(seconds=seconds)
            try:
                self._relays.turn_on(relay_id)
            except Exception:
                with self._lock:
                    self._ends.pop(relay_id, None)
                raise
        self._announce()

    def cancel(self, relay_id: str) -> bool:
        """Call off a relay's timer, leaving the relay as it is. Returns whether one ran."""
        with self._lock:
            cancelled = self._ends.pop(relay_id, None) is not None
        if cancelled:
            self._announce()
        return cancelled

    def _relays_changed(self) -> None:
        # A relay that went off owes nobody a switch-off. The service announces the
        # change itself, so nothing is announced here.
        state = self._relays.status()
        with self._lock:
            for relay_id in [r for r in self._ends if not state.get(r, False)]:
                del self._ends[relay_id]

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._tick)
            await self.expire()

    async def expire(self) -> list[str]:
        """Switch off every relay whose timer has run out. Returns their ids."""
        now = self._clock()
        with self._lock:
            due = [(relay_id, end) for relay_id, end in self._ends.items() if end <= now]
        expired: list[str] = []
        for relay_id, end in due:
            try:
                if await anyio.to_thread.run_sync(self._switch_off, relay_id, end):
                    expired.append(relay_id)
            except Exception:
                logger.exception(
                    "failed to switch a relay off on its timer", extra={"relay_id": relay_id}
                )
        return expired

    def _switch_off(self, relay_id: str, end: datetime) -> bool:
        with self._switching:
            with self._lock:
                if self._ends.get(relay_id) != end:
                    return False
                del self._ends[relay_id]
            self._relays.turn_off(relay_id)
        logger.info("relay timer ran out", extra={"relay_id": relay_id})
        return True
