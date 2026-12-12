"""The house plan over HTTP."""

from __future__ import annotations

from collections.abc import Callable
from http import HTTPStatus

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pihome_hub.accounts import Role, UserStore
from pihome_hub.app import create_app
from pihome_hub.config import Settings
from pihome_hub.relays import RelayService
from pihome_hub.security import CSRF_HEADER
from pihome_hub.storage import DatabaseUnavailableError, connect
from tests.conftest import RELAY_HEADERS

Body = dict[str, object]

EMPTY: Body = {"revision": 0, "columns": 16, "rows": 12, "areas": [], "places": []}
KITCHEN: Body = {"kind": "room", "label": "Kitchen", "x": 0, "y": 0, "width": 6, "height": 4}
HALL: Body = {"kind": "hall", "label": "Hall", "x": 4, "y": 2, "width": 4, "height": 4}
PORCH: Body = {"kind": "relay", "id": "porch-light", "x": 0.40625, "y": 0.25}
YARD: Body = {"kind": "sensor", "id": "yard", "x": 1.0, "y": 0.0}
GATE: Body = {"kind": "relay", "id": "gate-light", "x": 0.5, "y": 0.5}
PLAN: Body = {**EMPTY, "areas": [KITCHEN], "places": [PORCH]}

PASSWORD = "correct-horse-battery"


def get(client: TestClient) -> Body:
    response = client.get("/v1/plan", headers=RELAY_HEADERS)
    assert response.status_code == HTTPStatus.OK
    body: Body = response.json()
    return body


def put(client: TestClient, body: Body) -> tuple[int, Body]:
    response = client.put("/v1/plan", json=body, headers=RELAY_HEADERS)
    return response.status_code, response.json()


def put_status(client: TestClient, body: Body) -> int:
    return put(client, body)[0]


def test_an_empty_plan_reads_as_the_defaults(client: TestClient) -> None:
    assert get(client) == EMPTY


def test_a_save_moves_the_revision_and_reads_back_the_same(client: TestClient) -> None:
    status, body = put(client, PLAN)

    assert status == HTTPStatus.OK
    assert body == {**PLAN, "revision": 1}
    assert get(client) == body

    status, body = put(client, {**body, "areas": []})

    assert status == HTTPStatus.OK
    assert body["revision"] == 2
    assert body["areas"] == []


def test_areas_keep_their_order_and_places_are_sorted(client: TestClient) -> None:
    _, body = put(client, {**EMPTY, "areas": [HALL, KITCHEN], "places": [YARD, PORCH, GATE]})

    assert body["areas"] == [HALL, KITCHEN]
    assert body["places"] == [GATE, PORCH, YARD]


@pytest.mark.parametrize("revision", [0, 2])
def test_a_save_from_another_revision_is_a_conflict(client: TestClient, revision: int) -> None:
    put(client, PLAN)
    before = get(client)

    response = client.put("/v1/plan", json={**EMPTY, "revision": revision}, headers=RELAY_HEADERS)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json() == {"detail": "the plan changed since it was read"}
    assert get(client) == before


@pytest.mark.parametrize("key", sorted(EMPTY))
def test_every_key_is_required(client: TestClient, key: str) -> None:
    body = {k: v for k, v in EMPTY.items() if k != key}

    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


@pytest.mark.parametrize(
    "body",
    [
        {**EMPTY, "colour": "red"},
        {**EMPTY, "areas": [{**KITCHEN, "colour": "red"}]},
        {**EMPTY, "places": [{**PORCH, "colour": "red"}]},
    ],
    ids=["plan", "area", "place"],
)
def test_an_unknown_key_is_refused(client: TestClient, body: Body) -> None:
    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


@pytest.mark.parametrize(
    "body",
    [
        {**EMPTY, "revision": "0.5"},
        {**EMPTY, "revision": True},
        {**EMPTY, "revision": "1"},
        {**EMPTY, "revision": 10**20},
        {**EMPTY, "revision": -1},
        {**EMPTY, "areas": [{**KITCHEN, "x": 1.5}]},
        {**EMPTY, "places": [{**PORCH, "x": "0.5"}]},
    ],
)
def test_values_are_not_guessed_at(client: TestClient, body: Body) -> None:
    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


def test_a_whole_number_is_a_fraction(client: TestClient) -> None:
    status, body = put(client, {**EMPTY, "places": [{**PORCH, "x": 0, "y": 1}]})

    assert status == HTTPStatus.OK
    assert body["places"] == [{**PORCH, "x": 0.0, "y": 1.0}]


@pytest.mark.parametrize("place_id", ["A B", "porch-light\n", "a" * 65, "", "a_b"])
def test_a_bad_id_is_refused(client: TestClient, place_id: str) -> None:
    body = {**EMPTY, "places": [{**PORCH, "id": place_id}]}

    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


@pytest.mark.parametrize("kind", ["Room", "a_b", "a" * 33, "", "room\n"])
def test_a_bad_area_kind_is_refused(client: TestClient, kind: str) -> None:
    body = {**EMPTY, "areas": [{**KITCHEN, "kind": kind}]}

    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


def test_an_area_kind_the_hub_does_not_know_is_kept(client: TestClient) -> None:
    _, body = put(client, {**EMPTY, "areas": [{**KITCHEN, "kind": "wine-cellar"}]})

    assert body["areas"] == [{**KITCHEN, "kind": "wine-cellar"}]


@pytest.mark.parametrize("label", ["", "  ", " x", "x ", "a\nb", "\u202e", "a" * 101])
def test_a_bad_label_is_refused(client: TestClient, label: str) -> None:
    body = {**EMPTY, "areas": [{**KITCHEN, "label": label}]}

    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


@pytest.mark.parametrize("label", ["Кухня", "a" * 100, "Kid's room"])
def test_a_good_label_is_kept(client: TestClient, label: str) -> None:
    _, body = put(client, {**EMPTY, "areas": [{**KITCHEN, "label": label}]})

    assert body["areas"] == [{**KITCHEN, "label": label}]


@pytest.mark.parametrize(
    "body",
    [
        {**EMPTY, "areas": [{**KITCHEN, "x": 11, "width": 6}]},
        {**EMPTY, "areas": [{**KITCHEN, "y": 9, "height": 4}]},
        {**EMPTY, "areas": [{**KITCHEN, "width": 0}]},
        {**EMPTY, "areas": [{**KITCHEN, "height": 0}]},
        {**EMPTY, "areas": [{**KITCHEN, "x": -1}]},
        {**EMPTY, "columns": 3},
        {**EMPTY, "rows": 65},
        {**EMPTY, "places": [{**PORCH, "x": 1.01}]},
        {**EMPTY, "places": [{**PORCH, "y": -0.1}]},
        {**EMPTY, "places": [{**PORCH, "kind": "lamp"}]},
    ],
)
def test_out_of_bounds_is_refused(client: TestClient, body: Body) -> None:
    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


def test_the_refusal_names_the_area_off_the_grid(client: TestClient) -> None:
    body = {**EMPTY, "areas": [KITCHEN, {**KITCHEN, "x": 12}]}

    response = client.put("/v1/plan", json=body, headers=RELAY_HEADERS)

    assert "area 1" in response.text


def test_an_area_may_fill_the_grid_to_the_edge(client: TestClient) -> None:
    body = {**EMPTY, "columns": 64, "rows": 4, "areas": [{**KITCHEN, "width": 64, "height": 4}]}

    assert put_status(client, body) == HTTPStatus.OK


def _area(index: int) -> Body:
    return {**KITCHEN, "label": f"Room {index}", "width": 1, "height": 1}


def _place(index: int) -> Body:
    return {**PORCH, "id": f"relay-{index}"}


@pytest.mark.parametrize(
    ("count", "expected"), [(50, HTTPStatus.OK), (51, HTTPStatus.UNPROCESSABLE_ENTITY)]
)
def test_at_most_fifty_areas(client: TestClient, count: int, expected: int) -> None:
    body = {**EMPTY, "areas": [_area(i) for i in range(count)]}

    assert put_status(client, body) == expected


@pytest.mark.parametrize(
    ("count", "expected"), [(200, HTTPStatus.OK), (201, HTTPStatus.UNPROCESSABLE_ENTITY)]
)
def test_at_most_two_hundred_places(client: TestClient, count: int, expected: int) -> None:
    body = {**EMPTY, "places": [_place(i) for i in range(count)]}

    assert put_status(client, body) == expected


def test_an_item_placed_twice_is_refused(client: TestClient) -> None:
    body = {**EMPTY, "places": [PORCH, {**PORCH, "x": 0.5}]}

    assert put_status(client, body) == HTTPStatus.UNPROCESSABLE_ENTITY


def test_a_relay_and_a_sensor_may_share_an_id(client: TestClient) -> None:
    body = {**EMPTY, "places": [PORCH, {**PORCH, "kind": "sensor"}]}

    assert put_status(client, body) == HTTPStatus.OK


def test_areas_may_overlap(client: TestClient) -> None:
    assert put_status(client, {**EMPTY, "areas": [KITCHEN, HALL]}) == HTTPStatus.OK


class TestWhoMay:
    @pytest.fixture
    def login(self, client: TestClient, settings: Settings) -> Callable[[Role], TestClient]:
        store = UserStore(settings.database_path)
        for role in (Role.OPERATOR, Role.VIEWER):
            store.create(f"{role.value}-user", PASSWORD, role)

        def login(role: Role) -> TestClient:
            client.cookies.clear()
            credentials = {"username": f"{role.value}-user", "password": PASSWORD}
            assert client.post("/v1/session", json=credentials).status_code == HTTPStatus.CREATED
            return client

        return login

    def test_a_viewer_reads_and_may_not_save(self, login: Callable[[Role], TestClient]) -> None:
        client = login(Role.VIEWER)

        assert client.get("/v1/plan").status_code == HTTPStatus.OK
        response = client.put("/v1/plan", json=PLAN, headers={CSRF_HEADER: "1"})
        assert response.status_code == HTTPStatus.FORBIDDEN

    def test_a_refused_save_writes_nothing(self, login: Callable[[Role], TestClient]) -> None:
        login(Role.VIEWER).put("/v1/plan", json=PLAN, headers={CSRF_HEADER: "1"})
        client = login(Role.OPERATOR)
        assert client.put("/v1/plan", json=PLAN).status_code == HTTPStatus.FORBIDDEN

        assert client.get("/v1/plan").json() == EMPTY

    def test_an_operator_saves(self, login: Callable[[Role], TestClient]) -> None:
        client = login(Role.OPERATOR)

        response = client.put("/v1/plan", json=PLAN, headers={CSRF_HEADER: "1"})

        assert response.status_code == HTTPStatus.OK

    def test_nobody_is_unauthorised(self, client: TestClient) -> None:
        assert client.get("/v1/plan").status_code == HTTPStatus.UNAUTHORIZED
        assert client.put("/v1/plan", json=PLAN).status_code == HTTPStatus.UNAUTHORIZED


def test_a_store_that_fails_is_a_503(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> None:
        msg = "the card went away"
        raise DatabaseUnavailableError(msg)

    monkeypatch.setattr(app.state.plan, "plan", fail)

    response = client.get("/v1/plan", headers=RELAY_HEADERS)

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE


def test_the_plan_outlives_the_app(
    client: TestClient, settings: Settings, relay_service: RelayService
) -> None:
    _, saved = put(client, PLAN)

    with TestClient(create_app(settings, relay_service=relay_service)) as again:
        assert get(again) == saved


def test_a_row_the_rules_would_refuse_still_reads(client: TestClient, settings: Settings) -> None:
    """Rules can tighten later. What is already stored must not turn GET into a 500."""
    with connect(settings.database_path) as connection:
        connection.execute(
            "INSERT INTO plan_places (kind, item_id, x, y) VALUES ('relay', 'A B', 0.5, 0.5)"
        )
        connection.commit()

    assert get(client)["places"] == [{"kind": "relay", "id": "A B", "x": 0.5, "y": 0.5}]
