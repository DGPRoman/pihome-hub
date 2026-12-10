"""RelayTimers: a timer set by hand, and a limit on how long a relay stays on."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pihome_hub.automation import RelayAutomationStore, RelayTimers
from pihome_hub.relays import RelayService, UnknownRelayError
from pihome_hub.storage import prepare_database
from tests.conftest import build_relay_service

START = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def relays() -> RelayService:
    return build_relay_service()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def timers(relays: RelayService, clock: Clock) -> AsyncIterator[RelayTimers]:
    # A long tick, so only the tests call expire().
    timers = RelayTimers(relays, clock=clock, tick_seconds=3600)
    timers.start()
    yield timers
    await timers.aclose()


@pytest.mark.anyio
class TestTurnOnFor:
    async def test_switches_on_and_reports_the_end(
        self, timers: RelayTimers, relays: RelayService
    ) -> None:
        timers.turn_on_for("porch-light", 600)

        assert relays.state_of("porch-light") is True
        assert timers.ends_at("porch-light") == START + timedelta(seconds=600)

    async def test_switches_off_when_it_runs_out(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.turn_on_for("porch-light", 600)
        clock.advance(599)
        assert await timers.expire() == []

        clock.advance(1)
        assert await timers.expire() == ["porch-light"]
        assert relays.state_of("porch-light") is False
        assert timers.ends_at("porch-light") is None

    async def test_a_relay_switched_off_meanwhile_drops_the_timer(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.turn_on_for("porch-light", 600)
        relays.turn_off("porch-light")
        relays.turn_on("porch-light")
        clock.advance(600)

        assert timers.ends_at("porch-light") is None
        assert await timers.expire() == []
        assert relays.state_of("porch-light") is True

    async def test_cancel_leaves_the_relay_on(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.turn_on_for("porch-light", 600)

        assert timers.cancel("porch-light") is True
        clock.advance(600)
        assert await timers.expire() == []
        assert relays.state_of("porch-light") is True

    async def test_a_new_timer_replaces_the_old(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.turn_on_for("porch-light", 60)
        timers.turn_on_for("porch-light", 600)
        clock.advance(60)

        assert await timers.expire() == []
        assert relays.state_of("porch-light") is True

    async def test_an_unknown_relay_raises(self, timers: RelayTimers) -> None:
        with pytest.raises(UnknownRelayError):
            timers.turn_on_for("attic", 60)

    async def test_announces_a_new_timer(self, timers: RelayTimers) -> None:
        calls: list[None] = []
        timers.add_listener(lambda: calls.append(None))

        timers.turn_on_for("porch-light", 60)

        assert calls


@pytest.mark.anyio
async def test_the_running_task_switches_off(relays: RelayService) -> None:
    timers = RelayTimers(relays, tick_seconds=0.01)
    timers.start()
    try:
        timers.turn_on_for("porch-light", 0.05)
        for _ in range(100):
            if not relays.state_of("porch-light"):
                break
            await asyncio.sleep(0.01)
        assert relays.state_of("porch-light") is False
    finally:
        await timers.aclose()


@pytest.mark.anyio
class TestLimit:
    async def test_switches_off_after_the_limit(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.set_limit("porch-light", 3600)
        relays.turn_on("porch-light")
        assert timers.limit_ends_at("porch-light") == START + timedelta(hours=1)

        clock.advance(3599)
        assert await timers.expire() == []
        clock.advance(1)
        assert await timers.expire() == ["porch-light"]
        assert relays.state_of("porch-light") is False
        assert timers.limit_ends_at("porch-light") is None

    async def test_counts_again_from_each_switch_on(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.set_limit("porch-light", 3600)
        relays.turn_on("porch-light")
        clock.advance(1800)
        relays.turn_off("porch-light")
        relays.turn_on("porch-light")
        clock.advance(1800)

        assert await timers.expire() == []

    async def test_a_relay_already_on_counts_from_now(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        relays.turn_on("porch-light")
        clock.advance(7200)

        timers.set_limit("porch-light", 3600)

        assert await timers.expire() == []
        assert timers.limit_ends_at("porch-light") == clock.now + timedelta(hours=1)

    async def test_a_shorter_timer_wins(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.set_limit("porch-light", 3600)
        timers.turn_on_for("porch-light", 600)
        clock.advance(600)

        assert await timers.expire() == ["porch-light"]

    async def test_the_limit_cuts_a_longer_timer_short(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.set_limit("porch-light", 600)
        timers.turn_on_for("porch-light", 3600)
        clock.advance(600)

        assert await timers.expire() == ["porch-light"]
        assert timers.ends_at("porch-light") is None

    async def test_clearing_it_leaves_the_relay_on(
        self, timers: RelayTimers, relays: RelayService, clock: Clock
    ) -> None:
        timers.set_limit("porch-light", 600)
        relays.turn_on("porch-light")
        timers.set_limit("porch-light", None)
        clock.advance(600)

        assert await timers.expire() == []
        assert timers.limit("porch-light") is None

    async def test_a_relay_on_at_start_counts_from_start(
        self, relays: RelayService, clock: Clock
    ) -> None:
        relays.turn_on("porch-light")
        timers = RelayTimers(relays, clock=clock, tick_seconds=3600)
        timers.set_limit("porch-light", 600)
        timers.start()
        try:
            clock.advance(600)
            assert await timers.expire() == ["porch-light"]
        finally:
            await timers.aclose()

    async def test_is_kept_in_the_store(
        self, relays: RelayService, clock: Clock, tmp_path: Path
    ) -> None:
        path = tmp_path / "hub.db"
        prepare_database(path)
        RelayTimers(relays, store=RelayAutomationStore(path)).set_limit("porch-light", 7200)

        timers = RelayTimers(relays, store=RelayAutomationStore(path))
        timers.restore_limits()

        assert timers.limit("porch-light") == 7200
        assert timers.limit("gate-light") is None

    async def test_an_unknown_relay_raises(self, timers: RelayTimers) -> None:
        with pytest.raises(UnknownRelayError):
            timers.set_limit("attic", 600)
