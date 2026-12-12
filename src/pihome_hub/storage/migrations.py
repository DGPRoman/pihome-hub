"""Schema versioning, on SQLite's own ``user_version``.

No migration framework. The alternative is a dependency, a table, and a directory
of numbered files to express what a tuple already says — for a schema that will
holds accounts, their sessions and a row per device, and is not going to sprawl.

Rules for anything added here: append, never edit. A migration that has run on a
Pi is history, and rewriting it means two installations disagree about what
version 3 was.
"""

from __future__ import annotations

import sqlite3
from typing import Final

from pihome_hub.storage.errors import SchemaTooNewError

#: Applied in order. The index of a statement is its version, so the first is 1.
MIGRATIONS: Final[tuple[str, ...]] = (
    # 1 — accounts.
    """
    CREATE TABLE users (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        username      TEXT    NOT NULL,
        password_hash TEXT    NOT NULL,
        role          TEXT    NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
        disabled      INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
        created_at    TEXT    NOT NULL
    );
    -- Case-insensitively unique: 'Roman' and 'roman' being two accounts is a
    -- phishing affordance, not a feature.
    CREATE UNIQUE INDEX users_username_unique ON users (username COLLATE NOCASE);
    """,
    # 2 — login sessions.
    """
    CREATE TABLE sessions (
        -- The SHA-256 of the token, never the token. A stolen database therefore
        -- holds verifiers rather than credentials: the rows cannot be replayed.
        token_hash TEXT    PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT    NOT NULL,
        expires_at TEXT    NOT NULL
    ) WITHOUT ROWID;
    -- WITHOUT ROWID because every lookup is by that primary key: it keeps the row in
    -- the index rather than adding a second B-tree to reach it.

    -- Deleting an account ends its sessions, which is what ON DELETE CASCADE above
    -- says and why storage/database.py switches foreign keys on for every
    -- connection. Without the pragma that clause is decoration.
    CREATE INDEX sessions_user_id ON sessions (user_id);
    -- Expired rows are removed in bulk when a session is opened, which is a scan
    -- over this rather than over the table.
    CREATE INDEX sessions_expires_at ON sessions (expires_at);
    """,
    # 3 — where each declared HTTP device announced itself, and how it last answered.
    """
    CREATE TABLE devices (
        -- The id an operator declared in config/devices.yaml. No foreign key to
        -- point at: which devices exist is a statement in a file, not a row here,
        -- and rows whose id left that file are dropped at startup.
        id                TEXT PRIMARY KEY,
        -- Origin only, normalised, always a private address literal.
        address           TEXT NOT NULL,
        -- In the clear, unlike a password: this is presented to the device on every
        -- poll, so it has to be replayable and a hash would be useless. The file is
        -- chmod 0600 inside a 0700 state directory, which is the whole protection.
        api_key           TEXT NOT NULL,
        firmware          TEXT,
        announced_at      TEXT    NOT NULL,
        -- Everything below is written by the poller and reset by an announcement.
        reachable         INTEGER CHECK (reachable IN (0, 1)),
        last_polled_at    TEXT,
        last_seen_at      TEXT,
        unreachable_since TEXT,
        last_error        TEXT,
        -- The device's own status document as JSON text. Stored rather than parsed
        -- into columns so that a field the firmware adds costs no migration here.
        state             TEXT
    ) WITHOUT ROWID;
    -- WITHOUT ROWID for the same reason as sessions: every lookup is by that key.
    """,
    # 4 — one-time invitations to an account.
    """
    CREATE TABLE invitations (
        -- The SHA-256 of the token, never the token, as for sessions.
        token_hash TEXT    PRIMARY KEY,
        -- Unique: an account has at most one invitation outstanding, so issuing
        -- another replaces it and the link an admin was last shown is the only one
        -- that works. Deleting the account takes its invitation with it.
        user_id    INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT    NOT NULL,
        expires_at TEXT    NOT NULL
    ) WITHOUT ROWID;
    """,
    # 5 — when each session was last renewed, so renewal can wait a day in between.
    """
    -- The moment it was opened, until it is first renewed. Nullable only because
    -- SQLite cannot add a NOT NULL column without a default and no constant is
    -- right: the update below fills every existing row, and every session opened
    -- from here on writes it.
    ALTER TABLE sessions ADD COLUMN renewed_at TEXT;
    UPDATE sessions SET renewed_at = created_at;
    """,
    # 6 — the relays a person has turned automation off for.
    """
    -- A row is the exception, not a setting: a relay with no row is automatic. One
    -- added to config/relays.yaml is therefore automatic without anything being
    -- written here, which is what the API promises for every relay.
    CREATE TABLE automation_off (
        -- The id from config/relays.yaml. No foreign key, as for devices: which
        -- relays exist is a statement in a file. A row whose relay has left that
        -- file is inert and kept, because the instruction was about that light and
        -- holds again if it comes back.
        relay_id      TEXT PRIMARY KEY,
        -- Not read by the hub. Kept for whoever wonders why a light has not come on
        -- by itself in a while, and since when.
        turned_off_at TEXT NOT NULL
    ) WITHOUT ROWID;
    """,
    # 7 — the longest each relay may stay on. No row means no limit.
    """
    CREATE TABLE relay_limits (
        relay_id       TEXT    PRIMARY KEY,
        max_on_seconds INTEGER NOT NULL CHECK (max_on_seconds > 0)
    ) WITHOUT ROWID;
    """,
    # 8 — the house plan: a grid, the areas drawn on it, and where each relay and
    # sensor sits. The limits are the API's; these checks only keep out nonsense.
    """
    CREATE TABLE plan_meta (
        id           INTEGER PRIMARY KEY CHECK (id = 1),
        -- Moves on every save, so a client can tell its copy is out of date.
        revision     INTEGER NOT NULL CHECK (revision >= 1),
        -- Not "columns" and "rows": ROWS is an SQLite keyword.
        grid_columns INTEGER NOT NULL CHECK (grid_columns >= 1),
        grid_rows    INTEGER NOT NULL CHECK (grid_rows >= 1)
    );
    CREATE TABLE plan_areas (
        -- The order they are drawn in.
        position INTEGER PRIMARY KEY CHECK (position >= 0),
        kind     TEXT    NOT NULL CHECK (length(kind) BETWEEN 1 AND 32),
        label    TEXT    NOT NULL CHECK (length(label) BETWEEN 1 AND 100),
        x        INTEGER NOT NULL CHECK (x >= 0),
        y        INTEGER NOT NULL CHECK (y >= 0),
        width    INTEGER NOT NULL CHECK (width >= 1),
        height   INTEGER NOT NULL CHECK (height >= 1)
    );
    CREATE TABLE plan_places (
        kind    TEXT NOT NULL CHECK (kind IN ('relay', 'sensor')),
        item_id TEXT NOT NULL,
        -- Fractions of the plan's width and height, from the top left.
        x       REAL NOT NULL CHECK (x BETWEEN 0 AND 1),
        y       REAL NOT NULL CHECK (y BETWEEN 0 AND 1),
        PRIMARY KEY (kind, item_id)
    ) WITHOUT ROWID;
    """,
)

#: The schema this build understands.
LATEST_VERSION: Final = len(MIGRATIONS)


def current_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def migrate(connection: sqlite3.Connection) -> int:
    """Bring the database up to :data:`LATEST_VERSION`. Returns the version reached.

    Raises :class:`SchemaTooNewError` if the file was written by a later build.
    Refusing is the only safe answer: this one would read columns whose meaning it
    does not know, and writing to them would corrupt what the newer build stored.
    """
    version = current_version(connection)

    if version > LATEST_VERSION:
        msg = (
            f"the database is at schema version {version}, but this build only knows "
            f"version {LATEST_VERSION}. It was written by a newer pihome-hub; "
            "upgrade rather than downgrade."
        )
        raise SchemaTooNewError(msg)

    for index in range(version, LATEST_VERSION):
        # Each migration is one transaction, version bump included, so a failure
        # halfway leaves the database at the last version that fully applied.
        # executescript() commits first and then runs in autocommit, hence the
        # explicit BEGIN. No parameter binding: PRAGMA does not accept one, and the
        # value is a loop index over a tuple defined in this file.
        try:
            connection.executescript(
                f"BEGIN; {MIGRATIONS[index]}\nPRAGMA user_version = {index + 1}; COMMIT;"
            )
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise

    return LATEST_VERSION
