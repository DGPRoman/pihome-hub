"""The house plan on disk: one save at a time, each from the revision it read."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

import pytest

from pihome_hub.plan import Area, Place, PlaceKind, Plan, PlanConflictError, PlanStore
from pihome_hub.storage import DatabaseUnavailableError, prepare_database, writing

KITCHEN = Area("room", "Kitchen", 0, 0, 6, 4)
HALL = Area("hall", "Hall", 6, 0, 4, 4)
PORCH = Place(PlaceKind.RELAY, "porch-light", 0.40625, 0.25)
YARD = Place(PlaceKind.SENSOR, "yard", 1.0, 0.0)
PLAN = Plan(revision=0, columns=20, rows=10, areas=(HALL, KITCHEN), places=(YARD, PORCH))


@pytest.fixture
def path(tmp_path: Path) -> Path:
    path = tmp_path / "hub.db"
    prepare_database(path)
    return path


@pytest.fixture
def store(path: Path) -> PlanStore:
    return PlanStore(path)


def test_nothing_saved_reads_as_the_defaults(store: PlanStore) -> None:
    assert store.plan() == Plan(revision=0, columns=16, rows=12, areas=(), places=())


def test_a_save_reads_back(store: PlanStore) -> None:
    saved = store.replace(PLAN, base_revision=0)

    assert saved == replace(PLAN, revision=1, places=(PORCH, YARD))
    assert store.plan() == saved


def test_each_save_moves_the_revision(store: PlanStore) -> None:
    store.replace(PLAN, base_revision=0)

    assert store.replace(PLAN, base_revision=1).revision == 2


@pytest.mark.parametrize("base", [0, 2])
def test_a_conflict_changes_nothing(store: PlanStore, base: int) -> None:
    before = store.replace(PLAN, base_revision=0)

    with pytest.raises(PlanConflictError):
        store.replace(replace(PLAN, areas=()), base_revision=base)

    assert store.plan() == before


def test_a_row_the_schema_refuses_undoes_the_whole_save(store: PlanStore) -> None:
    before = store.replace(PLAN, base_revision=0)
    bad = replace(PLAN, areas=(KITCHEN, replace(HALL, width=0)), places=())

    with pytest.raises(DatabaseUnavailableError):
        store.replace(bad, base_revision=1)

    assert store.plan() == before


def test_a_save_that_waited_for_another_is_a_conflict(path: Path, store: PlanStore) -> None:
    """Both read revision 0; the one that took the lock second must not win."""
    outcome: list[BaseException | Plan] = []

    def save() -> None:
        try:
            outcome.append(store.replace(PLAN, base_revision=0))
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=save)
    with writing(path) as connection:
        worker.start()
        worker.join(timeout=0.3)
        assert worker.is_alive(), "the second save should be waiting for the lock"
        connection.execute(
            "INSERT INTO plan_meta (id, revision, grid_columns, grid_rows) VALUES (1, 1, 16, 12)"
        )
    worker.join(timeout=5)

    assert len(outcome) == 1
    assert isinstance(outcome[0], PlanConflictError)
    assert store.plan().revision == 1
