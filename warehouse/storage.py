"""SQLite schema, connection helpers and transaction boundaries.

Every mutation runs inside ``BEGIN IMMEDIATE``.  SQLite then grants the write
lock to exactly one transaction, which is what makes "uploads and seals take
effect in commit order" true, and what lets a reversal + re-booking be
committed together or not at all.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from .errors import BusyError

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    first_pending_month TEXT NOT NULL,
    current_pending_month TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- One row per ticket.  ``mode`` is fixed by the first accepted upload:
-- ``net`` keeps the booked values directly on this row, ``gross_tare`` keeps
-- them (and the revision cursor) on the current ``weighings`` row.
CREATE TABLE IF NOT EXISTS tickets (
    ticket_no        TEXT PRIMARY KEY,
    collection_month TEXT NOT NULL,
    mode             TEXT NOT NULL DEFAULT 'net'
                     CHECK (mode IN ('net', 'gross_tare')),
    current_revision INTEGER NOT NULL DEFAULT 1,
    street           TEXT NOT NULL DEFAULT '',
    weight_grams     INTEGER NOT NULL DEFAULT 0
                     CHECK (weight_grams >= 0),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

-- Every accepted gross / tare delivery.  ``booked_net_grams`` is the net of
-- the version that currently sits on the bottom table for this ticket, so
-- the next qualified version knows exactly what to reverse.
CREATE TABLE IF NOT EXISTS weighings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_no        TEXT NOT NULL REFERENCES tickets(ticket_no),
    revision         INTEGER NOT NULL CHECK (revision >= 1),
    collection_month TEXT NOT NULL,
    street           TEXT NOT NULL DEFAULT '',
    gross_grams      INTEGER CHECK (gross_grams IS NULL OR gross_grams >= 0),
    tare_grams       INTEGER CHECK (tare_grams IS NULL OR tare_grams >= 0),
    booked_net_grams INTEGER,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (ticket_no, revision)
);

CREATE TABLE IF NOT EXISTS batches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    filename       TEXT NOT NULL,
    pending_month  TEXT NOT NULL,
    uploaded_at    TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'net'
                   CHECK (kind IN ('net', 'gross', 'tare')),
    row_count      INTEGER NOT NULL,
    new_count      INTEGER NOT NULL,
    corrected_count INTEGER NOT NULL,
    noop_count     INTEGER NOT NULL,
    waiting_count  INTEGER NOT NULL DEFAULT 0,
    digest         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         INTEGER NOT NULL REFERENCES batches(id),
    ticket_no        TEXT NOT NULL REFERENCES tickets(ticket_no),
    revision         INTEGER NOT NULL,
    target_month     TEXT NOT NULL,
    collection_month TEXT NOT NULL,
    street           TEXT NOT NULL,
    grams            INTEGER NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('book', 'reverse')),
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookings_target
    ON bookings (target_month, street);
CREATE INDEX IF NOT EXISTS idx_bookings_ticket
    ON bookings (ticket_no, id);

CREATE TABLE IF NOT EXISTS snapshots (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    month                  TEXT NOT NULL UNIQUE,
    seq                    INTEGER NOT NULL UNIQUE,
    sealed_at              TEXT NOT NULL,
    total_current_grams    INTEGER NOT NULL,
    total_adjustment_grams INTEGER NOT NULL,
    total_grams            INTEGER NOT NULL,
    payload_json           TEXT NOT NULL
);
"""


def resolve_db_path(data_dir: str | None = None) -> str:
    explicit = os.environ.get("LEDGER_DB")
    if explicit:
        return explicit
    base = data_dir or os.environ.get("DATA_DIR") or "data"
    return os.path.join(base, "ledger.db")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    _migrate_columns(conn)
    return conn


# Columns added after the first release.  ``CREATE TABLE IF NOT EXISTS``
# leaves an existing table untouched, so older databases are widened here.
_ADDED_COLUMNS = {
    "tickets": [
        ("mode", "TEXT NOT NULL DEFAULT 'net'"),
        ("street", "TEXT NOT NULL DEFAULT ''"),
    ],
    "batches": [
        ("kind", "TEXT NOT NULL DEFAULT 'net'"),
        ("waiting_count", "INTEGER NOT NULL DEFAULT 0"),
    ],
}


def _migrate_columns(conn: sqlite3.Connection) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        try:
            present = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({table})")
            }
        except sqlite3.Error:
            continue
        if not present:
            continue
        for name, definition in columns:
            if name not in present:
                try:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                    )
                except sqlite3.Error:
                    pass


def ensure_schema(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


@contextmanager
def write_tx(db_path: str):
    """Serialised write transaction; rolls back on any exception."""

    conn = connect(db_path)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise BusyError("数据库正忙，本次操作未写入任何数据，请稍后重试") from exc
            raise
        try:
            yield conn
        except sqlite3.OperationalError as exc:
            _rollback_quietly(conn)
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise BusyError("数据库正忙，本次操作未写入任何数据，请稍后重试") from exc
            raise
        except BaseException:
            _rollback_quietly(conn)
            raise
        else:
            try:
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                _rollback_quietly(conn)
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise BusyError("数据库正忙，本次操作未提交") from exc
                raise
    finally:
        conn.close()


@contextmanager
def read_tx(db_path: str):
    """Consistent read snapshot across several SELECTs (WAL)."""

    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        try:
            conn.execute("COMMIT")
        except sqlite3.Error:
            pass
        conn.close()
