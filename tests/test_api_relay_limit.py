"""A relay's limit on how long it stays on, over HTTP."""

from __future__ import annotations

from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient

from tests.conftest import RELAY_HEADERS


def put_limit(client: TestClient, body: dict[str, object]) -> tuple[int, dict[str, object]]:
    response = client.put("/v1/relays/porch-light/limit", json=body, headers=RELAY_HEADERS)
    return response.status_code, response.json()


def test_no_relay_starts_with_a_limit(client: TestClient) -> None:
    relays = client.get("/v1/relays", headers=RELAY_HEADERS).json()["relays"]

    assert [(r["max_on_seconds"], r["limit_ends_at"]) for r in relays] == [(None, None)] * 2


def test_a_limit_is_reported(client: TestClient) -> None:
    status, body = put_limit(client, {"max_on_seconds": 7200})

    assert status == HTTPStatus.OK
    assert body["max_on_seconds"] == 7200
    assert body["limit_ends_at"] is None


def test_a_relay_on_reports_when_the_limit_ends(client: TestClient) -> None:
    put_limit(client, {"max_on_seconds": 7200})

    body = client.put("/v1/relays/porch-light", json={"on": True}, headers=RELAY_HEADERS).json()

    assert body["limit_ends_at"] is not None


def test_null_removes_it(client: TestClient) -> None:
    put_limit(client, {"max_on_seconds": 7200})

    _, body = put_limit(client, {"max_on_seconds": None})

    assert body["max_on_seconds"] is None


@pytest.mark.parametrize(
    "body",
    [{}, {"max_on_seconds": 59}, {"max_on_seconds": 86_401}, {"max_on_seconds": "600"}],
)
def test_a_bad_limit_is_refused(client: TestClient, body: dict[str, object]) -> None:
    status, _ = put_limit(client, body)

    assert status == HTTPStatus.UNPROCESSABLE_ENTITY


def test_an_unknown_relay_is_404(client: TestClient) -> None:
    response = client.put(
        "/v1/relays/attic/limit", json={"max_on_seconds": 600}, headers=RELAY_HEADERS
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
