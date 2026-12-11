"""Schema versioning: applying, resuming, and refusing to go backwards."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from pihome_hub.storage import (
    LATEST_VERSION,
    SchemaTooNewError,
    connect,
    current_version,
    migrate,
    migrations,
)


class TestMigrate:
    def test_an_empty_database_starts_at_version_zero(self, tmp_path: Path) -> None:
        with connect(tmp_path / "hub.db") as connection:
            assert current_version(connection) == 0

    def test_it_applies_every_migration_and_records_the_version(self, tmp_path: Path) -> None:
        with connect(tmp_path / "hub.db") as connection:
            assert migrate(connection) == LATEST_VERSION
            assert current_version(connection) == LATEST_VERSION

    def test_a_second_run_applies_nothing(self, tmp_path: Path) -> None:
        with connect(tmp_path / "hub.db") as connection:
            migrate(connection)
            # A migration re-applied would raise "table users already exists".
            assert migrate(connection) == LATEST_VERSION

    def test_it_resumes_from_a_partially_migrated_database(self, tmp_path: Path) -> None:
        """The case that matters once there are two: version 1 must not run again."""
        with connect(tmp_path / "hub.db") as connection:
            connection.executescript(migrations.MIGRATIONS[0])
            connection.execute("PRAGMA user_version = 1")

            assert migrate(connection) == LATEST_VERSION

    def test_a_migration_failing_halfway_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Power lost between two statements must not strand a table at the old version."""
        applied = len(migrations.MIGRATIONS)
        broken = (
            *migrations.MIGRATIONS,
            "CREATE TABLE a (x); CREATE TABLE b (x); CREATE TABLE a (x);",
        )
        monkeypatch.setattr(migrations, "MIGRATIONS", broken)
        monkeypatch.setattr(migrations, "LATEST_VERSION", len(broken))

        with connect(tmp_path / "hub.db") as connection:
            with pytest.raises(sqlite3.OperationalError, match="already exists"):
                migrate(connection)

            assert current_version(connection) == applied
            assert not connection.in_transaction
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
            assert not tables & {"a", "b"}

    def test_it_refuses_a_database_from_a_newer_build(self, tmp_path: Path) -> None:
        """Downgrading would read columns whose meaning this build does not know."""
        with connect(tmp_path / "hub.db") as connection:
            migrate(connection)
            connection.execute(f"PRAGMA user_version = {LATEST_VERSION + 1}")

            with pytest.raises(SchemaTooNewError, match="newer pihome-hub"):
                migrate(connection)


class TestTheUsersTable:
    @pytest.fixture
    def connection(self, tmp_path: Path) -> Iterator[sqlite3.Connection]:
        with connect(tmp_path / "hub.db") as connection:
            migrate(connection)
            yield connection

    def _insert(self, connection: sqlite3.Connection, username: str, role: str) -> None:
        connection.execute(
            "INSERT INTO users (username, password_hash, role, created_at)"
            " VALUES (?, 'hash', ?, '2026-01-01T00:00:00Z')",
            (username, role),
        )

    def test_it_accepts_each_role(self, connection: sqlite3.Connection) -> None:
        for index, role in enumerate(("admin", "operator", "viewer")):
            self._insert(connection, f"user{index}", role)

    def test_it_refuses_a_role_that_is_not_one_of_the_three(
        self, connection: sqlite3.Connection
    ) -> None:
        """The check constraint is the backstop for a role the API layer let through."""
        with pytest.raises(sqlite3.IntegrityError):
            self._insert(connection, "roman", "superuser")

    def test_usernames_differing_only_in_case_are_the_same_account(
        self, connection: sqlite3.Connection
    ) -> None:
        """'Roman' and 'roman' as two accounts is a phishing affordance."""
        self._insert(connection, "roman", "admin")

        with pytest.raises(sqlite3.IntegrityError):
            self._insert(connection, "Roman", "viewer")

    def test_disabled_is_a_flag_not_an_arbitrary_number(
        self, connection: sqlite3.Connection
    ) -> None:
        self._insert(connection, "roman", "admin")

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE users SET disabled = 2 WHERE username = 'roman'")


class TestTheMigrationListIsAppendOnly:
    def test_the_recorded_version_matches_the_number_of_migrations(self) -> None:
        """A migration deleted rather than appended to would silently renumber the rest."""
        assert len(migrations.MIGRATIONS) == LATEST_VERSION


class TestSessionsFromBeforeRenewal:
    def test_a_session_opened_before_counts_as_renewed_when_it_was_opened(
        self, tmp_path: Path
    ) -> None:
        """A live session survives the upgrade, and waits its day like any other."""
        with connect(tmp_path / "hub.db") as connection:
            for index in range(4):
                with connection:
                    connection.executescript(migrations.MIGRATIONS[index])
                    connection.execute(f"PRAGMA user_version = {index + 1}")
            connection.execute(
                "INSERT INTO users (id, username, password_hash, role, created_at)"
                " VALUES (1, 'roman', 'hash', 'admin', '2026-01-01T00:00:00Z')"
            )
            connection.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at)"
                " VALUES ('abc', 1, '2026-01-05T00:00:00Z', '2026-02-04T00:00:00Z')"
            )

            migrate(connection)

            renewed_at = connection.execute(
                "SELECT renewed_at FROM sessions WHERE token_hash = 'abc'"
            ).fetchone()[0]
        assert renewed_at == "2026-01-05T00:00:00Z"


class TestTheSessionsTable:
    @pytest.fixture
    def connection(self, tmp_path: Path) -> Iterator[sqlite3.Connection]:
        with connect(tmp_path / "hub.db") as connection:
            migrate(connection)
            connection.execute(
                "INSERT INTO users (id, username, password_hash, role, created_at)"
                " VALUES (1, 'roman', 'hash', 'admin', '2026-01-01T00:00:00Z')"
            )
            yield connection

    def _insert(self, connection: sqlite3.Connection, token_hash: str, user_id: int = 1) -> None:
        connection.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at)"
            " VALUES (?, ?, '2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z')",
            (token_hash, user_id),
        )

    def test_a_session_must_belong_to_an_account_that_exists(
        self, connection: sqlite3.Connection
    ) -> None:
        """The foreign key, which is only a rule because the pragma switches it on."""
        with pytest.raises(sqlite3.IntegrityError):
            self._insert(connection, "abc", user_id=404)

    def test_deleting_the_account_deletes_its_sessions(
        self, connection: sqlite3.Connection
    ) -> None:
        self._insert(connection, "abc")

        connection.execute("DELETE FROM users WHERE id = 1")

        assert connection.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0

    def test_one_row_per_token(self, connection: sqlite3.Connection) -> None:
        self._insert(connection, "abc")

        with pytest.raises(sqlite3.IntegrityError):
            self._insert(connection, "abc")

    def test_it_is_reached_by_its_primary_key_rather_than_a_rowid(
        self, connection: sqlite3.Connection
    ) -> None:
        """WITHOUT ROWID: one B-tree for a table every lookup enters by that key."""
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'sessions'"
        ).fetchone()[0]

        assert "WITHOUT ROWID" in sql


class TestTheAutomationOffTable:
    @pytest.fixture
    def connection(self, tmp_path: Path) -> Iterator[sqlite3.Connection]:
        with connect(tmp_path / "hub.db") as connection:
            migrate(connection)
            yield connection

    def _insert(self, connection: sqlite3.Connection, relay_id: str) -> None:
        connection.execute(
            "INSERT INTO automation_off (relay_id, turned_off_at)"
            " VALUES (?, '2026-10-01T21:00:00+00:00')",
            (relay_id,),
        )

    def test_it_starts_empty_so_every_relay_is_automatic(
        self, connection: sqlite3.Connection
    ) -> None:
        """No row is what automatic means, so an upgrade changes no relay's behaviour."""
        assert connection.execute("SELECT count(*) FROM automation_off").fetchone()[0] == 0

    def test_one_row_per_relay(self, connection: sqlite3.Connection) -> None:
        self._insert(connection, "porch-light")

        with pytest.raises(sqlite3.IntegrityError):
            self._insert(connection, "porch-light")

    def test_when_it_was_turned_off_is_required(self, connection: sqlite3.Connection) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO automation_off (relay_id) VALUES ('porch-light')")


class TestTheHousePlanTables:
    @pytest.fixture
    def connection(self, tmp_path: Path) -> Iterator[sqlite3.Connection]:
        with connect(tmp_path / "hub.db") as connection:
            migrate(connection)
            yield connection

    def test_a_database_from_before_gains_all_three(self, tmp_path: Path) -> None:
        with connect(tmp_path / "hub.db") as connection:
            for index in range(7):
                with connection:
                    connection.executescript(migrations.MIGRATIONS[index])
                    connection.execute(f"PRAGMA user_version = {index + 1}")

            migrate(connection)

            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        assert {"plan_meta", "plan_areas", "plan_places"} <= tables

    @pytest.mark.parametrize(("kind", "x"), [("lamp", 0.5), ("relay", 1.5)])
    def test_a_place_must_be_a_relay_or_sensor_on_the_plan(
        self, connection: sqlite3.Connection, kind: str, x: float
    ) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO plan_places (kind, item_id, x, y) VALUES (?, 'porch-light', ?, 0.5)",
                (kind, x),
            )

    def test_there_is_one_meta_row(self, connection: sqlite3.Connection) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO plan_meta (id, revision, grid_columns, grid_rows)"
                " VALUES (2, 1, 16, 12)"
            )

    def test_an_area_is_at_least_a_cell(self, connection: sqlite3.Connection) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO plan_areas (position, kind, label, x, y, width, height)"
                " VALUES (0, 'room', 'Kitchen', 0, 0, 0, 1)"
            )
