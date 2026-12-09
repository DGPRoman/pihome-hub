"""Live events: who announces a change, how it reaches a stream, and the stream itself."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pihome_hub.api.v1 import events
from pihome_hub.app import create_app
from pihome_hub.automation import AutomationEngine
from pihome_hub.live import RELAYS_TOPIC, LiveEvents, TooManySubscribersError, sensor_topic
from pihome_hub.relays import RelayService
from pihome_hub.sensors import SensorReading, SensorStore
from pihome_hub.storage import prepare_database
from tests.automation.test_engine import HOLD, make_relays, make_sensors, motion_rule
from tests.conftest import RELAY_HEADERS, SENSOR_HEADERS, build_relay_service, build_settings


class TestTheSensorStore:
    def test_last_motion_is_kept_through_later_reports_of_none(self) -> None:
        store = make_sensors()
        store.record("porch-motion", SensorReading(motion=True))
        seen = store.snapshot("porch-motion").last_motion_at

        store.record("porch-motion", SensorReading(motion=False))
        store.record("porch-motion", SensorReading(temperature=20.0))

        snapshot = store.snapshot("porch-motion")
        assert seen is not None
        assert snapshot.last_motion_at == seen
        assert snapshot.motion is False

    def test_no_motion_yet_means_no_last_motion(self) -> None:
        store = make_sensors()
        store.record("porch-motion", SensorReading(motion=False))
        assert store.snapshot("porch-motion").last_motion_at is None

    def test_every_recorded_reading_is_announced_with_its_device(self) -> None:
        store = make_sensors()
        heard: list[str] = []
        store.add_listener(heard.append)

        store.record("porch-motion", SensorReading(motion=True))
        store.record("gate-camera", SensorReading(motion=False))
        store.remove_listener(heard.append)
        store.record("porch-motion", SensorReading(motion=False))

        assert heard == ["porch-motion", "gate-camera"]

    def test_a_failing_listener_does_not_lose_the_reading(self) -> None:
        store = make_sensors()

        def broken(device_id: str) -> None:
            raise RuntimeError(device_id)

        store.add_listener(broken)
        store.record("porch-motion", SensorReading(motion=True))
        assert store.snapshot("porch-motion").motion is True


class TestTheRelayService:
    def test_a_change_is_announced_and_a_repeat_is_not(self) -> None:
        relays = build_relay_service()
        heard: list[None] = []
        relays.add_listener(lambda: heard.append(None))

        relays.turn_on("porch-light")
        relays.turn_on("porch-light")
        relays.toggle("porch-light")

        assert len(heard) == 2

    def test_a_failing_listener_does_not_fail_the_write(self) -> None:
        relays = build_relay_service()

        def broken() -> None:
            raise RuntimeError

        relays.add_listener(broken)
        assert relays.turn_on("porch-light") is True
        assert relays.state_of("porch-light") is True


@pytest.mark.anyio
class TestTheAutomationEngine:
    async def test_switching_automation_off_and_on_is_announced(self) -> None:
        engine = AutomationEngine(make_relays(), [], sensors=make_sensors())
        heard: list[None] = []
        engine.add_listener(lambda: heard.append(None))

        engine.set_automatic("porch-light", automatic=False)
        engine.set_automatic("porch-light", automatic=True)

        assert len(heard) == 2

    async def test_a_hold_is_announced_when_it_starts_and_when_it_ends(self) -> None:
        relays = make_relays()
        engine = AutomationEngine(relays, [motion_rule(hold=HOLD)], sensors=make_sensors())
        heard: list[None] = []
        engine.add_listener(lambda: heard.append(None))

        await engine.handle_reading(
            "porch-motion", SensorReading(motion=True), previous_motion=False
        )
        assert len(heard) == 1
        await asyncio.sleep(HOLD * 3)

        assert relays.state_of("porch-light") is False
        assert len(heard) == 2
        await engine.aclose()


@pytest.mark.anyio
class TestLiveEvents:
    async def test_a_change_reaches_every_subscriber_once(self) -> None:
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        first, second = live.subscribe(), live.subscribe()

        live.notify(RELAYS_TOPIC)
        live.notify(RELAYS_TOPIC)
        live.notify(sensor_topic("porch-motion"))
        await asyncio.sleep(0)

        for subscriber in (first, second):
            assert subscriber.wake.is_set()
            assert subscriber.take() == {RELAYS_TOPIC, "sensor:porch-motion"}
            assert not subscriber.wake.is_set()

    async def test_a_change_from_another_thread_is_delivered(self) -> None:
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        subscriber = live.subscribe()

        worker = threading.Thread(target=live.notify, args=(RELAYS_TOPIC,))
        worker.start()
        worker.join()
        await asyncio.wait_for(subscriber.wake.wait(), timeout=1)

        assert subscriber.take() == {RELAYS_TOPIC}

    async def test_the_number_of_streams_is_capped(self) -> None:
        live = LiveEvents(max_subscribers=1)
        live.subscribe()
        assert not live.has_room()
        with pytest.raises(TooManySubscribersError):
            live.subscribe()

    async def test_closing_wakes_and_ends_every_stream(self) -> None:
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        subscriber = live.subscribe()

        live.close()

        assert subscriber.closed
        assert subscriber.wake.is_set()
        assert not live.has_room()
        live.notify(RELAYS_TOPIC)  # after close: ignored, not an error

    def test_notify_before_the_loop_is_known_is_ignored(self) -> None:
        LiveEvents().notify(RELAYS_TOPIC)


def _state(relays: RelayService, sensors: SensorStore) -> SimpleNamespace:
    return SimpleNamespace(relays=relays, sensors=sensors, automation=None)


async def _next(stream: AsyncGenerator[str]) -> str:
    return await asyncio.wait_for(anext(stream), timeout=1)


@pytest.mark.anyio
class TestTheStream:
    async def test_it_opens_with_the_whole_house_then_sends_what_changed(self) -> None:
        relays, sensors = make_relays(), make_sensors()
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        stream = events.event_stream(_state(relays, sensors), live)

        assert (await _next(stream)).startswith("retry: ")
        opening_relays = await _next(stream)
        assert opening_relays.startswith("event: relays\ndata: ")
        assert '"id":"porch-light"' in opening_relays
        opening_sensors = await _next(stream)
        assert opening_sensors.startswith("event: sensors\ndata: ")

        sensors.record("porch-motion", SensorReading(motion=True))
        live.notify(sensor_topic("porch-motion"))
        relays.turn_on("porch-light")
        live.notify(RELAYS_TOPIC)

        changed_relays = await _next(stream)
        assert changed_relays.startswith("event: relays\n")
        assert '"on":true' in changed_relays
        changed_sensor = await _next(stream)
        assert changed_sensor.startswith("event: sensor\n")
        assert '"motion":true' in changed_sensor
        assert '"last_motion_at":"' in changed_sensor

        await stream.aclose()
        assert live.subscriber_count == 0

    async def test_a_quiet_house_gets_keep_alives(self) -> None:
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        stream = events.event_stream(
            _state(make_relays(), make_sensors()), live, keepalive_seconds=0.01
        )
        for _ in range(3):
            await _next(stream)

        assert await _next(stream) == ": keep-alive\n\n"
        await stream.aclose()

    async def test_it_ends_on_its_own_so_the_session_is_checked_again(self) -> None:
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        stream = events.event_stream(
            _state(make_relays(), make_sensors()), live, keepalive_seconds=0.01, max_seconds=0.05
        )
        frames = [frame async for frame in stream]

        assert len(frames) >= 3
        assert live.subscriber_count == 0

    async def test_it_ends_when_the_hub_shuts_down(self) -> None:
        live = LiveEvents()
        live.bind(asyncio.get_running_loop())
        stream = events.event_stream(_state(make_relays(), make_sensors()), live)
        for _ in range(3):
            await _next(stream)

        live.close()

        with pytest.raises(StopAsyncIteration):
            await _next(stream)
        assert live.subscriber_count == 0

    async def test_an_unknown_topic_or_device_sends_nothing(self) -> None:
        state = _state(make_relays(), make_sensors())
        assert events._render(state, "nonsense") is None
        assert events._render(state, sensor_topic("no-such-device")) is None


SENSORS_YAML = """
devices:
  - id: porch-motion
    label: "Porch motion"
"""


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    sensors = tmp_path / "sensors.yaml"
    sensors.write_text(SENSORS_YAML)
    settings = build_settings(sensor_config_path=sensors, database_path=tmp_path / "hub.db")
    prepare_database(settings.database_path)
    # Short enough that a stream ends inside the test, so the test client, which
    # reads a response to its end, gets one.
    monkeypatch.setattr(events, "MAX_STREAM_SECONDS", 0.3)
    monkeypatch.setattr(events, "KEEPALIVE_SECONDS", 0.05)
    return TestClient(create_app(settings, relay_service=build_relay_service()))


class TestTheRoute:
    def test_it_needs_a_key_or_a_session(self, client: TestClient) -> None:
        with client:
            assert client.get("/v1/events").status_code == HTTPStatus.UNAUTHORIZED

    def test_the_sensor_key_cannot_read_the_house_through_it(self, client: TestClient) -> None:
        with client:
            response = client.get("/v1/events", headers=SENSOR_HEADERS)
            assert response.status_code == HTTPStatus.UNAUTHORIZED

    def test_it_streams_the_house(self, client: TestClient) -> None:
        with client:
            response = client.get("/v1/events", headers=RELAY_HEADERS)

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert "event: relays\n" in response.text
        assert "event: sensors\n" in response.text
        assert ": keep-alive" in response.text

    def test_a_full_house_of_streams_is_refused(self, client: TestClient) -> None:
        with client:
            live: LiveEvents = client.app.state.live  # type: ignore[attr-defined]
            while live.has_room():
                live.subscribe()
            response = client.get("/v1/events", headers=RELAY_HEADERS)

        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
