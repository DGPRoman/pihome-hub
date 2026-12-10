"""Switch-off deadlines a person sets.

Two kinds. A timer is "on for ten minutes": set with one write, called off by the
next. A limit is "never on longer than two hours": kept per relay, stored, and
counted from each time the relay goes on, whoever switched it.

Neither answers to a rule's trigger or to whether the relay's automation is on.
Both end when the relay goes off by any hand.

One task checks every deadline each tick, rather than a task per deadline. The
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

from pihome_hub.automation.store import RelayAutomationStore
from pihome_hub.relays import RelayService

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RelayTimers:
    """Switches relays off when a timer or a limit runs out."""

    def __init__(
        self,
        relays: RelayService,
        *,
        store: RelayAutomationStore | None = None,
        clock: Callable[[], datetime] = _utc_now,
        tick_seconds: float = 1.0,
    ) -> None:
        self._relays = relays
        #: Where limits are kept. Without one they last as long as this object.
        self._store = store
        self._clock = clock
        self._tick = tick_seconds
        #: Guards every dict below and ``_listeners``.
        self._lock = threading.Lock()
        #: Held across a deadline check and the write it leads to, so a deadline
        #: moved in between is never acted on by the one it replaced.
        self._switching = threading.Lock()
        #: When each running timer ends.
        self._ends: dict[str, datetime] = {}
        #: Each relay's limit, in seconds.
        self._limits: dict[str, int] = {}
        #: Since when each relay that is on has counted against its limit.
        self._on_since: dict[str, datetime] = {}
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task[None] | None = None

    def restore_limits(self) -> None:
        """Read the stored limits back. Called once at startup."""
        if self._store is None:
            return
        limits = self._store.limits()
        with self._lock:
            self._limits = dict(limits)

    def start(self) -> None:
        """Begin watching relays and deadlines. Call inside the running loop."""
        self._relays.add_listener(self._relays_changed)
        self._relays_changed()
        self._task = asyncio.get_running_loop().create_task(self._run(), name="pihome-relay-timers")

    async def aclose(self) -> None:
        self._relays.remove_listener(self._relays_changed)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` when a timer or limit changes. Quick, must not raise."""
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

    def limit(self, relay_id: str) -> int | None:
        """The longest this relay may stay on, in seconds, or ``None`` for no limit."""
        with self._lock:
            return self._limits.get(relay_id)

    def limit_ends_at(self, relay_id: str) -> datetime | None:
        """When the limit will switch this relay off, or ``None`` if it will not."""
        with self._lock:
            return self._limit_end(relay_id)

    def _limit_end(self, relay_id: str) -> datetime | None:
        limit = self._limits.get(relay_id)
        since = self._on_since.get(relay_id)
        if limit is None or since is None:
            return None
        return since + timedelta(seconds=limit)

    def _deadline(self, relay_id: str) -> datetime | None:
        ends = [d for d in (self._ends.get(relay_id), self._limit_end(relay_id)) if d is not None]
        return min(ends, default=None)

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

    def set_limit(self, relay_id: str, seconds: int | None) -> None:
        """Set or clear a relay's limit. Stored first. Raises for an unknown relay.

        A relay already on counts from now, not from when it went on, so setting a
        limit never switches a light off the moment it is set.
        """
        self._relays.config_for(relay_id)
        if self._store is not None:
            self._store.set_limit(relay_id, seconds)
        with self._lock:
            if seconds is None:
                self._limits.pop(relay_id, None)
            else:
                self._limits[relay_id] = seconds
            if relay_id in self._on_since:
                self._on_since[relay_id] = self._clock()
        self._announce()

    def _relays_changed(self) -> None:
        # The service announces the change itself, so nothing is announced here.
        state = self._relays.status()
        now = self._clock()
        with self._lock:
            for relay_id, on in state.items():
                if not on:
                    self._ends.pop(relay_id, None)
                    self._on_since.pop(relay_id, None)
                elif relay_id not in self._on_since:
                    self._on_since[relay_id] = now

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._tick)
            await self.expire()

    async def expire(self) -> list[str]:
        """Switch off every relay whose timer or limit has run out. Returns their ids."""
        now = self._clock()
        with self._lock:
            due = [
                (relay_id, deadline)
                for relay_id in {*self._ends, *self._on_since}
                if (deadline := self._deadline(relay_id)) is not None and deadline <= now
            ]
        expired: list[str] = []
        for relay_id, deadline in sorted(due):
            try:
                if await anyio.to_thread.run_sync(self._switch_off, relay_id, deadline):
                    expired.append(relay_id)
            except Exception:
                logger.exception(
                    "failed to switch a relay off on its timer", extra={"relay_id": relay_id}
                )
        return expired

    def _switch_off(self, relay_id: str, deadline: datetime) -> bool:
        with self._switching:
            with self._lock:
                if self._deadline(relay_id) != deadline:
                    return False
                self._ends.pop(relay_id, None)
                self._on_since.pop(relay_id, None)
            self._relays.turn_off(relay_id)
        logger.info("relay switched off by its timer or limit", extra={"relay_id": relay_id})
        return True
