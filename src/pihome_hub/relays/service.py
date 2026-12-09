"""Relay domain logic.

Resolves configuration into hardware state at startup and exposes logical
on/off/toggle operations — independent of both the transport (HTTP, landing in
Phase 3) and the backend (mock or real GPIO).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Mapping

from pihome_hub.relays.backend import RelayBackend
from pihome_hub.relays.errors import (
    RelayConfigError,
    RelayHardwareError,
    RelayServiceClosedError,
    UnknownRelayError,
)
from pihome_hub.relays.models import RelayConfig

logger = logging.getLogger(__name__)


class RelayService:
    """Owns every configured relay for the lifetime of the process."""

    def __init__(self, backend: RelayBackend, relays: Iterable[RelayConfig]) -> None:
        self._backend = backend
        self._relays: dict[str, RelayConfig] = {}
        self._state: dict[str, bool] = {}
        #: Set once close() has run. Three callers release this service — __main__'s
        #: finally, the lifespan's owned branch, and the self-call that unwinds a
        #: part-way startup — and only their current ordering kept a second close
        #: from writing to a pin that had already been given back.
        self._closed = False
        # Route handlers are sync `def`, so Starlette runs them in a threadpool.
        # `toggle` is a read-modify-write over shared state: two concurrent toggles
        # of one relay would both observe the old value and both write the same new
        # one, silently collapsing two presses into one. Reentrant because the group
        # operations hold the lock while calling the single-relay path.
        self._lock = threading.RLock()
        #: Called, with no arguments, after a relay's state changes. The service does
        #: not know who listens; the lifespan uses it to tell open clients.
        self._listeners: list[Callable[[], None]] = []

        seen_pins: dict[int, str] = {}
        for relay in relays:
            if relay.id in self._relays:
                msg = f"duplicate relay id {relay.id!r}"
                raise RelayConfigError(msg)
            if relay.pin in seen_pins:
                msg = f"pin {relay.pin} is used by both {seen_pins[relay.pin]!r} and {relay.id!r}"
                raise RelayConfigError(msg)
            seen_pins[relay.pin] = relay.id
            self._relays[relay.id] = relay

        for relay in self._relays.values():
            # Any failure here is a hardware or permissions problem, and the backend
            # raises its own exception types. Translate at this boundary so startup
            # can report something actionable instead of a foreign traceback.
            try:
                initial = self._resolve_initial_state(relay)
                self._backend.setup_output(relay.pin, active_low=relay.active_low, initial=initial)
            except Exception as exc:
                self.close()
                raise RelayHardwareError(relay.id, relay.pin, exc) from exc

            self._state[relay.id] = initial
            logger.info(
                "relay ready",
                extra={"relay_id": relay.id, "pin": relay.pin, "initial_on": initial},
            )

    def _resolve_initial_state(self, relay: RelayConfig) -> bool:
        if relay.initial_state == "on":
            return True
        if relay.initial_state == "off":
            return False

        level = self._backend.read_level(relay.pin, active_low=relay.active_low)
        if level is None:
            # De-energised, not energised. "Preserve" cannot preserve what could
            # not be read, and of the two guesses only one of them closes a mains
            # circuit on a house nobody is watching.
            logger.warning(
                "could not read the relay's level; starting it de-energised",
                extra={"relay_id": relay.id, "pin": relay.pin},
            )
            return False
        return level

    def _require(self, relay_id: str) -> RelayConfig:
        try:
            return self._relays[relay_id]
        except KeyError:
            raise UnknownRelayError(relay_id) from None

    @property
    def closed(self) -> bool:
        """True once :meth:`close` has run. The pins are gone and will not return."""
        with self._lock:
            return self._closed

    def _set(self, relay_id: str, *, on: bool) -> bool:
        relay = self._require(relay_id)
        with self._lock:
            if self._closed:
                raise RelayServiceClosedError(relay.id)
            try:
                self._backend.write(relay.pin, on=on)
            except Exception as exc:
                # Translated rather than allowed to escape. gpiozero's own exception
                # types reached the API as an unhandled 500 with a foreign traceback,
                # which is the same failure this class was introduced at startup to
                # prevent — startup was simply the only place anyone had met it.
                #
                # _state is deliberately left where it was. The write may or may not
                # have reached the pin; what is certain is that nothing confirmed it,
                # and of the two ways to be wrong, reporting a relay as on when it
                # might be off is the one that gets somebody hurt.
                raise RelayHardwareError(relay.id, relay.pin, exc, action="drive") from exc
            changed = self._state[relay.id] != on
            self._state[relay.id] = on
        if changed:
            self._announce()
        return on

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` after any relay changes state. It must be quick and not raise."""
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
                # A listener is a courtesy to whoever is watching. Failing it must not
                # turn a relay write that succeeded into an error.
                logger.exception("a relay change listener failed")

    def turn_on(self, relay_id: str) -> bool:
        return self._set(relay_id, on=True)

    def turn_off(self, relay_id: str) -> bool:
        return self._set(relay_id, on=False)

    def toggle(self, relay_id: str) -> bool:
        relay = self._require(relay_id)
        with self._lock:
            return self._set(relay.id, on=not self._state[relay.id])

    def status(self) -> Mapping[str, bool]:
        """The logical state this process last set for each relay.

        Still answers after :meth:`close`, and then it is a record rather than a
        reading: the pins have been released and the board is following its own idle
        level, so the last value driven may no longer be the truth. Reading is left
        working on purpose — shutdown logging and diagnostics run at exactly that
        moment, and raising there would replace a plain answer with a traceback.
        Callers that need to know can ask :attr:`closed`.
        """
        with self._lock:
            return dict(self._state)

    def state_of(self, relay_id: str) -> bool:
        """Current logical state of one relay. Raises for an unknown id.

        Subject to the same caveat as :meth:`status` once the service is closed.
        """
        relay = self._require(relay_id)
        with self._lock:
            return self._state[relay.id]

    def config_for(self, relay_id: str) -> RelayConfig:
        """Static configuration of one relay. Raises for an unknown id."""
        return self._require(relay_id)

    @property
    def configured(self) -> Mapping[str, RelayConfig]:
        """Every configured relay, in declaration order."""
        return dict(self._relays)

    def turn_on_all(self) -> Mapping[str, bool]:
        with self._lock:
            for relay_id in self._relays:
                self._set(relay_id, on=True)
            return self.status()

    def turn_off_all(self) -> Mapping[str, bool]:
        with self._lock:
            for relay_id in self._relays:
                self._set(relay_id, on=False)
            return self.status()

    def toggle_all(self) -> Mapping[str, bool]:
        """Invert every relay independently, based on its own current state.

        The tempting alternative — read one "representative" relay, then apply its
        inverse to all of them — quietly destroys information: any relay that had
        drifted out of sync, through a manual flip or a dropped request, gets
        overridden by an unrelated pin's level. Toggling each relay against its own
        state cannot desync relays that agreed, nor worsen a disagreement.
        """
        with self._lock:
            for relay_id in self._relays:
                self._set(relay_id, on=not self._state[relay_id])
            return self.status()

    def close(self) -> None:
        """Drive each relay to its configured shutdown state, then release its pin.

        Each relay is handled independently: one backend that fails must not strand
        the others, so shutdown leaves nothing claimed.

        Releasing a pin returns it to an input with no pull, so the relay ends up
        following the board's idle level once this process is gone — driving a state
        here governs the window before that, not the state afterwards.

        Idempotent. The second call must not reach the backend: writing to a pin that
        has already been given back raises from the backend and is logged as a
        failure to drive a relay, which reads as a hardware fault during shutdown
        when nothing at all is wrong.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for relay in self._relays.values():
                if relay.id not in self._state:
                    # Never successfully claimed — nothing to drive or release. This
                    # happens when a failure part-way through startup unwinds.
                    continue
                if relay.shutdown_state != "leave":
                    desired = relay.shutdown_state == "on"
                    try:
                        self._backend.write(relay.pin, on=desired)
                        self._state[relay.id] = desired
                    except Exception:
                        logger.exception(
                            "failed to drive relay to its shutdown state",
                            extra={"relay_id": relay.id, "pin": relay.pin},
                        )
                try:
                    self._backend.close(relay.pin)
                except Exception:
                    logger.exception(
                        "failed to release relay pin",
                        extra={"relay_id": relay.id, "pin": relay.pin},
                    )
