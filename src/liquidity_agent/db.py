"""SQLite connections and transactions."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

SCHEMA_VERSION = 3
BUSY_TIMEOUT_SECONDS = 30


class Database:
    """Opens one short-lived connection per unit of work, so it is safe to share across threads."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("use a file: each connection to :memory: is a separate database")
        with self._connect() as conn:
            _enable_wal(conn)
            # Take the write lock before reading the version, so two processes cannot both migrate.
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise RuntimeError(f"unsupported schema version {version}")
                for step in range(version + 1, SCHEMA_VERSION + 1):
                    for statement in _statements(step):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {step}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            # Without this, INSERT OR REPLACE would delete rows without firing the delete triggers.
            conn.execute("PRAGMA recursive_triggers = ON")
            conn.execute("PRAGMA synchronous = FULL")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """A consistent snapshot: every query inside sees the same committed state."""
        with self._connect() as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                conn.execute("ROLLBACK")

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """Holds the write lock from the start, so checks made inside stay true until commit."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


class Joined:
    """Runs a Ledger's operations inside a transaction that is already open."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        yield self._conn

    write = read


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL, waiting for other processes that are opening the same new file.

    SQLite can report "database is locked" here at once, ignoring the busy timeout.
    """
    deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def _statements(step: int) -> Iterator[str]:
    """Split one schema file. executescript() is avoided because it commits the open transaction."""
    buffer = ""
    text = files(__package__).joinpath(f"schema_{step}.sql").read_text("utf-8")
    for line in text.splitlines(True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""
