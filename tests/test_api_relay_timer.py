"""Switching a relay on for a while, over HTTP."""

from __future__ import annotations

from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient

from tests.conftest import RELAY_HEADERS


def put(client: TestClient, body: dict[str, object]) -> tuple[int, dict[str, object]]:
    response = client.put("/v1/relays/porch-light", json=body, headers=RELAY_HEADERS)
    return response.status_code, response.json()


def test_every_relay_reports_no_timer(client: TestClient) -> None:
    relays = client.get("/v1/relays", headers=RELAY_HEADERS).json()["relays"]

    assert [relay["timer_ends_at"] for relay in relays] == [None, None]


def test_on_for_switches_on_and_reports_the_end(client: TestClient) -> None:
    status, body = put(client, {"on": True, "for_seconds": 600})

    assert status == HTTPStatus.OK
    assert body["on"] is True
    assert body["timer_ends_at"] is not None


def test_a_plain_write_calls_the_timer_off(client: TestClient) -> None:
    put(client, {"on": True, "for_seconds": 600})

    _, body = put(client, {"on": True})

    assert body["on"] is True
    assert body["timer_ends_at"] is None


def test_switching_off_calls_the_timer_off(client: TestClient) -> None:
    put(client, {"on": True, "for_seconds": 600})

    _, body = put(client, {"on": False})

    assert body["timer_ends_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"on": False, "for_seconds": 60},
        {"on": True, "for_seconds": 0},
        {"on": True, "for_seconds": 86_401},
        {"on": True, "for_seconds": "60"},
        {"on": True, "for_seconds": 1.5},
    ],
)
def test_a_bad_timer_is_refused(client: TestClient, body: dict[str, object]) -> None:
    status, _ = put(client, body)

    assert status == HTTPStatus.UNPROCESSABLE_ENTITY


def test_the_group_route_takes_no_timer(client: TestClient) -> None:
    response = client.put("/v1/relays", json={"on": True, "for_seconds": 60}, headers=RELAY_HEADERS)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
