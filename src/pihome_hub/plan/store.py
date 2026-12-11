"""The house plan, on disk.

Ids are not checked against the configuration: like ``automation_off``, a place
whose relay left the file is inert and comes back with it. Clients skip ids they
do not know.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from pihome_hub.plan.models import (
    DEFAULT_COLUMNS,
    DEFAULT_ROWS,
    Area,
    Place,
    PlaceKind,
    Plan,
    PlanConflictError,
)
from pihome_hub.storage import DatabaseUnavailableError, connect, writing


class PlanStore:
    """The house plan's grid, areas and places, on disk."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @contextmanager
    def _wrapped(
        self, open_: Callable[[Path], AbstractContextManager[sqlite3.Connection]], verb: str
    ) -> Iterator[sqlite3.Connection]:
        try:
            with open_(self._path) as connection:
                yield connection
        except sqlite3.Error as exc:
            msg = f"could not {verb} the house plan at {self._path}: {exc}"
            raise DatabaseUnavailableError(msg) from exc

    def plan(self) -> Plan:
        with self._wrapped(connect, "read") as connection:
            # One transaction, so the three reads see the same save.
            connection.execute("BEGIN")
            plan = _read(connection)
            connection.commit()
        return plan

    def replace(self, plan: Plan, *, base_revision: int) -> Plan:
        """Make ``plan`` the whole plan, if the stored one is still ``base_revision``.

        Raises :class:`PlanConflictError` and writes nothing otherwise. The revision
        of ``plan`` itself is ignored: the saved one is ``base_revision + 1``.
        """
        with self._wrapped(writing, "write") as connection:
            row = connection.execute("SELECT revision FROM plan_meta WHERE id = 1").fetchone()
            if (row[0] if row else 0) != base_revision:
                msg = "the plan changed since it was read"
                raise PlanConflictError(msg)
            connection.execute("DELETE FROM plan_areas")
            connection.execute("DELETE FROM plan_places")
            connection.executemany(
                "INSERT INTO plan_areas (position, kind, label, x, y, width, height)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (position, a.kind, a.label, a.x, a.y, a.width, a.height)
                    for position, a in enumerate(plan.areas)
                ],
            )
            connection.executemany(
                "INSERT INTO plan_places (kind, item_id, x, y) VALUES (?, ?, ?, ?)",
                [(p.kind.value, p.id, p.x, p.y) for p in plan.places],
            )
            connection.execute(
                "INSERT INTO plan_meta (id, revision, grid_columns, grid_rows) VALUES (1, ?, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET revision = excluded.revision,"
                " grid_columns = excluded.grid_columns, grid_rows = excluded.grid_rows",
                (base_revision + 1, plan.columns, plan.rows),
            )
            return _read(connection)


def _read(connection: sqlite3.Connection) -> Plan:
    meta = connection.execute(
        "SELECT revision, grid_columns, grid_rows FROM plan_meta WHERE id = 1"
    ).fetchone()
    areas = connection.execute(
        "SELECT kind, label, x, y, width, height FROM plan_areas ORDER BY position"
    ).fetchall()
    places = connection.execute(
        "SELECT kind, item_id, x, y FROM plan_places ORDER BY kind, item_id"
    ).fetchall()
    return Plan(
        revision=int(meta["revision"]) if meta else 0,
        columns=int(meta["grid_columns"]) if meta else DEFAULT_COLUMNS,
        rows=int(meta["grid_rows"]) if meta else DEFAULT_ROWS,
        areas=tuple(
            Area(
                str(a["kind"]),
                str(a["label"]),
                int(a["x"]),
                int(a["y"]),
                int(a["width"]),
                int(a["height"]),
            )
            for a in areas
        ),
        places=tuple(
            Place(PlaceKind(p["kind"]), str(p["item_id"]), float(p["x"]), float(p["y"]))
            for p in places
        ),
    )
